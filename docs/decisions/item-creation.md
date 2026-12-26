# Decision: the Connector may create ERPNext Items for Retail Tower products

**Jira**: RTV-147 | **Status**: 🟢 OWNER-ACCEPTED (2026-12-25, "creating only") | IMPLEMENTED in `connector/item_setup/`, switched off for every tenant
**Contract**: `erpnext-connector/item-setup-feed.yaml` (Backend-Core)
**Changes**: spec 004 FR-005 and SC-004, spec 006 FR-003 and SC-003, README non-goals

## Before

The Connector was not allowed to search for or create an Item anywhere. A person created each Item in ERPNext, typed its
code in the Admin Console and confirmed the link. A sale of a product without a confirmed link is refused for ERPNext.

## Decision

A separate item setup module may look for the Item of a Retail Tower product and create the missing one, only when
Backend-Core asks for it through the feed.

- **Posting is unchanged.** Sales, returns, counts, transfers and purchases still use the Item reference they are given.
  They never resolve, search for, create or substitute an Item.
- **Creating only.** An existing Item is never changed, renamed, merged, disabled or deleted.
- **Backend-Core decides.** The Connector reports what it found. It never links an Item to a product.
- **Authority is unchanged.** Retail Tower owns products and prices. The Item is the accounting identity.
- **Off by default.** Creating needs a platform-side approval for each tenant, given only after the owner agrees. A
  tenant's own users cannot give it. The setting is for the whole tenant, because links are not per store.

## Rules for the module

1. **One Item per product.** Item gets a unique field, `rt_product_ref`. Without the field or its unique index the module
   reports `not_ready` and does nothing; posting goes on.
2. **Search, then create.** By product reference, then by barcode or SKU, then by name; again just before each insert.
   Anything found stops the insert.
3. **Names.** Compared in the form cut to 140 characters. Items that carry another product's reference are left out,
   because two products may have the same name. The whole name is kept, escaped, in the description. ERPNext's database
   compares without case and accents, so it may show one possible match too many, never one too few.
4. **Code.** The code Backend-Core sends, `RT-<product>`, also when the site names Items by a series.
5. **Unit.** From the signed list (`mapping-uom.md`), never guessed. Names for the same unit that lead to different
   ERPNext units hold the product. A product with no recorded unit is not sent until a person chooses one.
6. **Tax.** None is written. A group that sets a tax, itself or through a group above it, holds the product.
7. **Price, cost, stock.** None is written. The first receipt or the opening balances give the cost.
8. **Group.** The Stock Settings default when it is a leaf, else the first leaf. ERPNext copies the group's own defaults
   (warehouse, accounts, supplier) to the Item, as it does for an Item made by hand; this is accepted.
9. **Batches.** Flags follow the product. If the site has batches switched off, the product is held.
10. **Each insert stands alone**: it has its own savepoint and is committed before the next product. A uniqueness error
    or a deadlock is a race only when the product reference is found afterwards; otherwise the product is held, or
    asked about again.

## When something goes wrong

- **Wrong unit, no stock entry yet:** a person corrects the unit on the Item in ERPNext.
- **Wrong unit, stock entries exist:** ERPNext refuses the change. A person settles the stock and disables the Item.
  Then they remove its barcodes and change its item name, and an administrator clears its `rt_product_ref` (read-only on
  the form); otherwise the old Item is found again. Then the link is retired in Retail Tower and a new Item is asked for.
  Its code ends in `-2`.
- **ERPNext restored from a backup:** Items created after the backup are missing, and their sales are refused. Before
  sales are offered again, the operator lists the missing Items and asks again for those Retail Tower made (RTV-149,
  runbook "After an ERPNext restore"). The Item is made again with the same code, name, unit, tracking and barcodes,
  only under the same approval. The link does not change. Any other missing Item is created by hand.
- **The approval is withdrawn while a request is being worked on:** that request may still finish. No product is
  started after the 10 minutes it lives, and no new request is offered.
- **Renaming or merging a created Item in ERPNext breaks its link.** People change the name, not the code.
