# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-140 — an item that cannot be posted now waits by itself; the items behind it go on.

The feed is offered in order and the saved cursor moves only after a whole page. So an item that always needs more
time than the job has (300 seconds) was offered first on every run, was cut off every run, and nothing behind it was
posted. Such an item now waits:

- **slow** — the run ended in the middle of it, two runs in a row. The run leaves a mark before each item and takes it
  away after it, so the next run finds the mark however the run ended: at the time limit, or killed. The first cut
  can be bad luck: it was the last of a long page. The next run offers it first, with the whole limit.
- **refused** — Backend-Core refused the answer (409, 404). If it offers the item again all the same, it has no
  outcome for it, so the item is tried again later. Before, the cursor moved past it and it was never offered again.
- **behind** — it belongs to a waiting item and could not be posted without it: a return whose sale waits, a sale of
  goods whose receipt waits. ERPNext's "no" is not told to Backend-Core (:class:`AnswerWithheld`), because it would be
  final, or would use up a retry. A stock count waits without being tried when an earlier movement of one of its Items
  waits. A Product Bundle counts as the Items inside it.

Nothing is refused because it waits. The cursor stays before the first waiting item, so Backend-Core offers it again on
every run; what was answered is not offered again. A waiting item is tried again at growing intervals, after the rest
of the run (and an item behind it as soon as nothing before it waits). Every second try of a slow item is made in its
order instead, before the others: it may need nearly the whole limit, which the end of a busy run never has. A document that exists already is found by its key as always: nothing is posted twice.

Frappe-free. The list is kept by the caller (Connector Settings, ``posting_waiting_items``), where a person can read it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from .contracts import OutcomeAckRequest, PostingWorkItem

SLOW, REFUSED, BEHIND = "slow", "refused", "behind"
_CUTS_BEFORE_WAITING = 2
_HOUR = 3600.0
_FIRST_WAIT = {SLOW: _HOUR, REFUSED: 300.0, BEHIND: 300.0}
_LONGEST_WAIT = 8 * _HOUR
_NOT_POSTED = frozenset({"permanently_rejected", "failed_transient"})
# The kinds that never bring stock in. Behind any other waiting kind, a "no" can be a mere lack of its stock. A transfer
# dispatch is not one of them: Backend-Core offers the receipt at the other store only after the dispatch is posted.
_BRINGS_NO_STOCK = frozenset(
	{"sale_post", "purchase_return", "supplier_payment", "opening_ledger", "drawer_cash", "stock_write_off"}
)


class AnswerWithheld(BaseException):
	"""ERPNext said no to an item that belongs to a waiting one. Not an ``Exception`` on purpose: no handler of a
	posting leg may turn it into another answer."""


def item_codes(item: PostingWorkItem) -> frozenset[str]:
	"""The ERPNext Items the work item moves or bills."""
	if item.sale is not None:
		return frozenset(line.erpnext_item_ref.name for line in item.sale.lines)
	if item.kind == "stock_write_off":
		return frozenset({item.stock_write_off.item_code})
	bodies = (
		item.count,
		item.transfer,
		item.receipt,
		item.purchase_receipt,
		item.purchase_invoice,
		item.purchase_return,
		item.opening_stock,
	)
	return frozenset(line.item_code for body in bodies if body is not None for line in body.lines)


def documents(item: PostingWorkItem) -> frozenset[str]:
	"""The Retail Tower documents the work item is, or names. A reversal carries its sale's id as its own."""
	named: list[str | None] = [item.external_id]
	if item.supplier_payment is not None:
		named += [a.invoice_external_id for a in item.supplier_payment.allocations]
		named += [c.return_external_id for c in item.supplier_payment.credits]
	if item.purchase_return is not None:
		named += [item.purchase_return.receipt_external_id, item.purchase_return.invoice_external_id]
	return frozenset(name for name in named if name)


class WaitingItems:
	"""The waiting items of one site, and what one run learns about them.

	``entries`` maps a work item's reference to ``{kind, document, reason, tries, next_try}``. An entry without
	``next_try`` is tried in its order: it was cut off once, or it is a count that waits for an earlier movement. ``save`` is called with the entries at every change.
	"""

	def __init__(
		self,
		entries: dict | None,
		*,
		save: Callable[[dict], None],
		now: Callable[[], float],
		time_limited: bool,
		components: Callable[[frozenset[str]], frozenset[str]] = lambda codes: frozenset(),
	) -> None:
		self._entries: dict[str, dict] = dict(entries or {})
		self._save, self._now, self._time_limited = save, now, time_limited
		self._components = components
		self._goods_of: dict[str, frozenset[str]] = {}
		self._after_a_cut = False
		self._offered: set[str] = set()
		self._ahead: list[PostingWorkItem] = []
		if all(e["reason"] == BEHIND for e in self._entries.values()):
			self._keep({})

	def _keep(self, left: dict[str, dict]) -> None:
		"""Only ``left`` still waits. When a slow or refused item is gone, the items behind it get their turn again:
		one that belongs to another waiting item is put back when it is tried."""
		if left == self._entries:
			return
		if any(e["reason"] != BEHIND for ref, e in self._entries.items() if ref not in left):
			left = {ref: e for ref, e in left.items() if e["reason"] != BEHIND}
		self._entries = left
		self._save(left)

	# ------------------------------------------------------------------ what happened to an item

	def cut_off(self, mark: dict) -> dict | None:
		"""The last run ended in the middle of the item of ``mark``. Its entry when it waits from now on."""
		self._after_a_cut = True
		tries = self._tries(mark["ref"], SLOW) + 1
		waits = tries >= _CUTS_BEFORE_WAITING
		return self._put(mark, SLOW, tries, self._next_try(SLOW, tries - 1) if waits else None)

	def answer_refused(self, item: PostingWorkItem) -> dict | None:
		"""Backend-Core refused the answer. The entry when it did so before and still offers the item."""
		tries = self._tries(item.work_item_ref, REFUSED) + 1
		self.wait(item)
		entry = self._put(mark_of(item), REFUSED, tries, self._next_try(REFUSED, tries))
		return entry if tries > 1 else None

	def withheld(self, item: PostingWorkItem) -> None:
		tries = self._tries(item.work_item_ref, BEHIND) + 1
		self.wait(item)
		self._put(mark_of(item), BEHIND, tries, self._next_try(BEHIND, tries))

	def postpone(self, item: PostingWorkItem) -> None:
		"""The run failed at a waiting item. Tried again at once, it could end every run before the others get theirs."""
		entry = self._entries.get(item.work_item_ref)
		if entry is not None and entry["next_try"]:
			self._put(mark_of(item), entry["reason"], entry["tries"], self._next_try(BEHIND, 1))

	def finished(self, item: PostingWorkItem) -> None:
		self._ahead = [w for w in self._ahead if w.work_item_ref != item.work_item_ref]
		if item.work_item_ref in self._entries:
			self._keep({ref: e for ref, e in self._entries.items() if ref != item.work_item_ref})

	def wait(self, item: PostingWorkItem) -> None:
		"""``item`` is not posted in this run: what comes after it is compared with it."""
		if all(w.work_item_ref != item.work_item_ref for w in self._ahead):
			self._goods(item)
			self._ahead.append(item)

	def _tries(self, ref: str, reason: str) -> int:
		entry = self._entries.get(ref)
		return entry["tries"] if entry is not None and entry["reason"] == reason else 0

	def _next_try(self, reason: str, waits: int) -> str:
		delay = min(_FIRST_WAIT[reason] * 2 ** min(waits - 1, 10), _LONGEST_WAIT)
		return datetime.fromtimestamp(self._now() + delay, UTC).isoformat(timespec="seconds")

	def _put(self, mark: dict, reason: str, tries: int, next_try: str | None) -> dict | None:
		entry = {
			"kind": mark["kind"],
			"document": mark["document"],
			"reason": reason,
			"tries": tries,
			"next_try": next_try,
		}
		self._entries[mark["ref"]] = entry
		self._save(self._entries)
		return entry if next_try else None

	# ------------------------------------------------------------------ what to do with an item

	def must_wait(self, item: PostingWorkItem) -> bool:
		"""Whether the item is left for later when its turn in the feed comes."""
		self._offered.add(item.work_item_ref)
		entry = self._entries.get(item.work_item_ref)
		if self._ahead:
			self._goods(
				item
			)  # read now: not in the middle of its posting, where a failed read could look like a "no"
		if self._counts_after(item):
			if entry is None:
				self._put(mark_of(item), BEHIND, 0, None)
			self.wait(item)
			return True
		if entry is None or not entry["next_try"]:
			return False
		if entry["reason"] == SLOW and entry["tries"] % 2 and self._is_due(entry) and not self._after_a_cut:
			return False  # this time it gets the whole limit; never two runs in a row, or the others get none
		self.wait(item)
		return True

	def _goods(self, item: PostingWorkItem) -> frozenset[str]:
		"""The Items whose stock ``item`` moves, those inside a Product Bundle included."""
		ref = item.work_item_ref
		if ref not in self._goods_of:
			codes = item_codes(item)
			self._goods_of[ref] = codes | self._components(codes) if codes else codes
		return self._goods_of[ref]

	def _needs(self, item: PostingWorkItem, waiting: PostingWorkItem) -> bool:
		"""Whether a "no" to ``item`` may only mean that ``waiting`` is not posted yet."""
		if documents(item) & documents(waiting):
			return True
		return waiting.kind not in _BRINGS_NO_STOCK and bool(self._goods(item) & self._goods(waiting))

	def _counts_after(self, item: PostingWorkItem) -> bool:
		"""Whether ``item`` counts goods that an earlier movement still has to move."""
		return item.kind == "inventory_count" and any(
			waiting.kind != "inventory_count" and self._goods(item) & self._goods(waiting)
			for waiting in self._before(item)
		)

	def withholds(self, item: PostingWorkItem, ack: OutcomeAckRequest) -> bool:
		"""Whether this "no" stays unsaid because an item before it waits."""
		if ack.outcome not in _NOT_POSTED:
			return False
		return any(self._needs(item, waiting) for waiting in self._before(item))

	def _before(self, item: PostingWorkItem) -> Iterable[PostingWorkItem]:
		for waiting in self._ahead:
			if waiting.work_item_ref == item.work_item_ref:
				return
			yield waiting

	@property
	def any_left(self) -> bool:
		"""Whether an item of this run is still without an answer: the cursor must stay before it."""
		return bool(self._ahead)

	def _is_due(self, entry: dict, overdue: float = 0.0) -> bool:
		if not self._time_limited:
			return True
		return datetime.fromisoformat(entry["next_try"]).timestamp() + overdue <= self._now()

	def due(self, overdue: float = 0.0) -> list[PostingWorkItem]:
		"""The waiting items of this run whose time has come: the slow ones last, because one that is cut off again
		ends the run; else the fewest tries first. Without a time limit (a bench console) every one is due.
		``overdue``: only those whose time came that many seconds ago."""
		due = []
		for item in self._ahead:
			entry = self._entries.get(item.work_item_ref)
			if entry is None or not entry["next_try"] or self._counts_after(item):
				continue
			if self._is_due(entry, overdue):
				due.append(((entry["reason"] == SLOW, entry["tries"]), item))
		return [item for _, item in sorted(due, key=lambda pair: pair[0])]

	def forget_unoffered(self) -> None:
		"""The whole feed was read: an entry Backend-Core no longer offers has its outcome (or is held there)."""
		self._keep({ref: e for ref, e in self._entries.items() if ref in self._offered})


def mark_of(item: PostingWorkItem) -> dict:
	return {"ref": item.work_item_ref, "kind": item.kind, "document": item.external_id}
