"""Phase 3 concept catalogue: the hand-reviewed INPUT of the knowledge ingest (not a data file, not generated).

Each KnowledgeConcept lists where a source defines it. Every passage carries a quote that the ingest checks against
the real file (Walden: printed page; Taylor, Odoo, assignment HTML: lines). A quote that is not found stops the ingest,
so this file cannot invent text. Summaries are short paraphrases and are never labelled quotes.

Rules this file follows (ontology section 16):
  * THEORY is what a source says in general. It is not evidence about the factory. Odoo pages are THEORY with
    definition_variant "system_doc": how Odoo 18 documents a feature, not which options this factory enabled.
  * RELATED_CONCEPT is stored only where a source text connects two concepts. A resemblance of mine (an Odoo feature that
    "looks like" a book idea) is an ANALOGY and stays out of the graph (it lives in docs/knowledge_analysis.md).
  * MEASURED_BY is stored only where a CSV field really records the thing, and says how well it fits:
    exact | variant (the field records a neighbouring or differently-started event) | input_only (the field is only an
    input of the concept's calculation).
  * Nothing here says what the factory should do. Where a source gives no advice (a second source, a safety-stock
    formula, a purchase-approval workflow) the concept says so in `not_covered_note`, and the `absent` checks prove the
    search terms have no hits in that source when the ingest runs.
"""
from __future__ import annotations

CATALOGUE_VERSION = "phase3-catalogue-1"

WALDEN = "knowledge/books/Walden_Intro_Supply_Chain_and_Operations_Management_2021.pdf"
TAYLOR = "knowledge/books/Taylor_Principles_of_Scientific_Management_1911.txt"
ASSIGNMENT = "00_START_HERE_Requirements.html"


def W(page, quote, variant="general", label="DIRECT", to=None):
    """Walden passage by PRINTED page (page range when the passage crosses a page break)."""
    return {"src": "walden", "doc": WALDEN, "page_from": page, "page_to": to or page, "quote": quote,
            "variant": variant, "label": label}


def T(ls, le, quote, label="DIRECT"):
    return {"src": "taylor", "doc": TAYLOR, "ls": ls, "le": le, "quote": quote, "variant": "general", "label": label}


def O(file, ls, le, quote, label="DIRECT"):
    return {"src": "odoo", "doc": f"knowledge/odoo-docs/{file}", "file": file, "ls": ls, "le": le, "quote": quote,
            "variant": "system_doc", "label": label}


def A(ls, le, quote, label="DIRECT"):
    return {"src": "assignment", "doc": ASSIGNMENT, "ls": ls, "le": le, "quote": quote, "variant": "operational",
            "label": label}


def M(table, columns, fit, derivation):
    """MEASURED_BY: concept -> tables/<table>.csv, with the columns that measure it."""
    return {"table": table, "columns": [f"{table}.{c}" for c in columns], "fit": fit, "derivation": derivation}


REPL = "inventory/warehouses_storage/replenishment"
LEADT = f"{REPL}/lead_times.rst"
RECV = "inventory/shipping_receiving/daily_operations"
QM = "quality/quality_management"

OP_LT_DERIV = ("lead_time_days = date(receipts.gate_date) - date(purchase_orders.approved_at); receipts reach their PO "
               "through purchase_order_lines (receipts.po_line_id -> purchase_order_lines.po_id -> purchase_orders.po_id)")

CONCEPTS: list[dict] = [
    # ------------------------------------------------------------------ lead time family
    {"id": "LeadTime", "label": "Lead time", "kind": "concept",
     "summary": "Time from placing an order for a product or component until it is received. Three sources start the clock "
                "at three different events: Walden at the order, Odoo at PO confirmation, this pack at PO approval "
                "(see OperationalLeadTime).",
     "not_covered_note": "No source defines lead-time variability, a percentile method or a supplier lead-time benchmark "
                         "(Walden has no 'P90' or 'percentile'). Walden's definition is not the pack's definition.",
     "passages": [
         W(164, "lead time is the time from you order a product or component until the time you receive it"),
         W(271, "the lead time (time from placing the order until the order is received) for each component of the product"),
         W(250, "this is known as the lead time or customer wait times", label="PARTIAL"),
         O(LEADT, 35, 36, "number of days from the confirmation of a purchase order (PO) to the receipt of products"),
     ],
     "measured_by": [
         M("purchase_orders", ["approved_at"], "variant",
           "Walden counts from the order; the data starts at PO approval. Same two fields as OperationalLeadTime, so the "
           "start event is NOT the book's: use OperationalLeadTime for numbers. " + OP_LT_DERIV),
         M("receipts", ["gate_date"], "variant", "End event: gate entry (the book says 'receive'). " + OP_LT_DERIV)],
     "absent": [{"source": "walden", "terms": ["percentile", r"\bP90\b"]}]},

    {"id": "OperationalLeadTime", "label": "Operational lead time (pack definition)", "kind": "metric",
     "summary": "Whole calendar days from PO approval to gate entry, as the assignment defines lead time for this pack. "
                "A different start event from Walden's and Odoo's definitions.",
     "method": "lead_time_days = date(receipts.gate_date) - date(purchase_orders.approved_at), calendar days; default "
               "population = same_day + valid (ontology 8.1); excluded counts are always disclosed.",
     "passages": [A(200, 200, "Lead time (in this pack) days from PO approval to gate entry")],
     "measured_by": [
         M("purchase_orders", ["approved_at"], "exact", OP_LT_DERIV),
         M("receipts", ["gate_date"], "exact", OP_LT_DERIV)]},

    {"id": "LeadTimeSpread", "label": "Lead-time spread (P90 minus median)", "kind": "metric",
     "summary": "Per supplier, the 90th percentile minus the median of operational lead time over the default population.",
     "method": "P90 (linear interpolation between order statistics, type 7) minus median of lead_time_days per vendor "
               "(ontology 8.2). The assignment gives no quantile method; the method is fixed by this design.",
     "passages": [A(268, 268, "most variable lead time (P90 minus median)"),
                  A(200, 200, "P90 the value 90% of cases are at or below", label="PARTIAL")],
     "measured_by": [
         M("purchase_orders", ["approved_at", "vendor_id"], "exact",
           "lead_time_days per receipt grouped by purchase_orders.vendor_id; spread = P90 - median. " + OP_LT_DERIV),
         M("receipts", ["gate_date"], "exact", "gate_date month selects the window. " + OP_LT_DERIV)]},

    {"id": "OpenPO", "label": "Open purchase order", "kind": "metric",
     "summary": "A PO with at least one line not fully received. The assignment uses the term; the rule is this design's.",
     "method": "outstanding_qty = qty - qty_received per PO line; a line is open iff outstanding_qty > 0; a PO is open iff "
               "one line is open; approved (approved_at set) and draft are reported separately (ontology 8.3).",
     "not_covered_note": "The assignment uses 'open POs' but does not define it; Walden and Odoo give no rule for it.",
     "passages": [A(267, 267, "Who should follow up on his open POs?", label="PARTIAL")],
     "measured_by": [
         M("purchase_order_lines", ["qty", "qty_received"], "exact", "outstanding_qty = qty - qty_received per line"),
         M("purchase_orders", ["approved_at", "status"], "exact", "approved versus draft, kept as two counts")]},

    {"id": "LongestComponentLeadTime", "label": "Planning horizon must cover the longest lead time", "kind": "concept",
     "summary": "A plan has to look at least as far ahead as the longest component lead time.",
     "passages": [
         W(164, "The near-term capacity plan has to extend out at least as long as the longest lead time"),
         W(271, "The planning process for the MRP must exceed the longest lead time for components for the product being produced.")]},

    {"id": "TimePhasing", "label": "Time-phasing (back off by the lead time)", "kind": "concept",
     "summary": "MRP orders an item earlier than its need date by that item's lead time.",
     "passages": [
         W(272, "This is simply backing off the required number of days, weeks, or months specified in the Bill of Materials under the lead time."),
         W(273, "the item needs to be ordered 12 weeks before it is needed", label="PARTIAL")]},

    # ------------------------------------------------------------------ safety stock, reorder point, inventory
    {"id": "SafetyStock", "label": "Safety stock", "kind": "concept",
     "summary": "Stock held above normal levels to protect against higher demand, longer replenishment times or demand "
                "variability. General theory, not a statement about this factory.",
     "not_covered_note": "Walden gives no statistical formula, standard deviation, z-score or percentile method for sizing "
                         "it. No CSV field stores a safety stock, minimum or reorder point, so none is linked to data and "
                         "nothing here says this factory holds or needs one.",
     "passages": [
         W(404, "to prevent against increased demands or lead times, longer than normal replenishment times or variability in demands for a product"),
         W(381, "Safety stock is stockage above normal stock levels to help prevent a stockout due to increased demands for the product, longer than normal lead times for replenishment, or variability in the levels of the demand for the product."),
         W(382, "quantity of stock on hand to sustain operations in the event the demand rate changes unusually or the replenishment time becomes longer than expected", label="PARTIAL")],
     "absent": [{"source": "walden", "terms": ["standard deviation", "z-score", "z score", "percentile"]}]},

    {"id": "Rec_SafetyStock", "label": "Book advice: how safety stock is set", "kind": "recommendation", "support": "DIRECT",
     "summary": "Walden says safety stock is usually a set number of days of supply above the normal level, or a percentage of "
                "lead-time demand, and that it need not be held for every item.",
     "not_covered_note": "A general description of practice, not a quantity for any item here. No service level or formula.",
     "passages": [
         W(404, "Safety stock is usually set as either a set number of days of supply above the normal stockage level or a percentage of the lead time demand."),
         W(382, "Safety stock does not need to be carried for every item.", label="PARTIAL")]},

    {"id": "ReorderPoint", "label": "Reorder point", "kind": "concept",
     "summary": "The stock level at which a replenishment order is placed: demand during the lead time, plus safety stock if "
                "used (ROP = D x LT, or (D x LT) + SS).",
     "not_covered_note": "No CSV field stores a reorder point or minimum. Odoo's reordering-rule pages never use the term "
                         "'reorder point'.",
     "passages": [
         W(397, "If a reorder point (ROP) is used the calculation can be a very simple calculation as shown in Formula 16-1."),
         W(398, "ROP = (D x LT) + SS (if safety stock is used)"),
         W(412, "The reorder point uses demand during the replenishment time and the length of the replenishment time to prevent stockouts and determine when to order.")],
     "absent": [{"source": "odoo", "terms": ["reorder point"]}]},

    {"id": "DependentDemand", "label": "Dependent demand", "kind": "concept",
     "summary": "Demand for an item that follows from the demand for another product; its level comes from the Master "
                "Production Schedule.",
     "passages": [W(398, "the inventory level of a dependent demand item is dictated by the Master Production Schedule")]},

    {"id": "InventoryManagement", "label": "Inventory management (balance of carrying and shortage cost)", "kind": "concept",
     "summary": "Inventory is held to cover normal demand; the manager balances carrying cost against shortage cost.",
     "not_covered_note": "No holding-cost, ordering-cost or demand-rate field exists in the CSVs, so an economic order "
                         "quantity cannot be computed from data alone.",
     "passages": [
         W(397, "The inventory manager must find the right balance between carrying costs and shortage costs."),
         W(412, "The third question may be the most important question of all-when to order.", label="PARTIAL")],
     "measured_by": [
         M("inventory_snapshots", ["snapshot_date", "rm_code", "so_id", "qty_usable"], "variant",
           "stock on hand per raw material on twelve snapshot dates; rows are tagged by sales order, so a figure is stock "
           "'for an SO', not a pooled level")]},

    # ------------------------------------------------------------------ suppliers and sourcing
    {"id": "SupplierVariability", "label": "Supplier / supply-chain variability", "kind": "concept",
     "summary": "Variation in supply (for example lead time) that Walden says collaboration and information sharing reduce, "
                "and safety stock protects against.",
     "not_covered_note": "Walden and Odoo define no variability statistic, no supplier scorecard and no on-time-in-full "
                         "metric for inbound supply (search terms: scorecard, supplier rating, percentile).",
     "passages": [
         W(55, "collaborate with suppliers to share information to reduce the variability in the supply chain"),
         W(54, "reduced variability in the supply chain lead to shorter cycle times", label="PARTIAL")],
     "measured_by": [
         M("purchase_orders", ["approved_at", "vendor_id"], "variant",
           "observed lead time per vendor (see LeadTimeSpread). The book names no statistic; the spread is this design's."),
         M("receipts", ["gate_date"], "variant", "end event of the observed lead time"),
         M("purchase_order_lines", ["promised_date"], "variant",
           "slip = gate_date - promised_date is one possible reading; a promised date in the CSV is often old and is not "
           "the supplier's current commitment (see messages)")],
     "absent": [{"source": "walden", "terms": ["scorecard", "supplier rating", "percentile"]}]},

    {"id": "Rec_SupplierCollaboration", "label": "Book advice: collaborate with suppliers", "kind": "recommendation",
     "support": "PARTIAL",
     "summary": "Walden says to collaborate with suppliers and share information to reduce variability, and to cultivate them.",
     "not_covered_note": "The text speaks of collaboration and cultivation. It does not mention follow-up cadence, chasing "
                         "open orders or expediting.",
     "passages": [
         W(55, "It is equally important to collaborate with suppliers to share information to reduce the variability in the supply chain", label="PARTIAL"),
         W(55, "Cultivating suppliers means seeking to understand what drives them and establishing long-term relationships with the suppliers.", label="PARTIAL")]},

    {"id": "SingleSourcing", "label": "Single sourcing", "kind": "concept",
     "summary": "Using one supplier although several sources exist. Walden separates this from sole sourcing.",
     "not_covered_note": "Walden does not say how many suppliers a factory should have.",
     "passages": [
         W(56, "Single sourcing occurs when there are multiple sources for the product, raw material, or service."),
         W(57, "Whatever the reason, choosing to do business with one source when there are several or many sources is still single sourcing."),
         W(57, "The obvious advantage is the partnering with one supplier.", label="PARTIAL")],
     "measured_by": [
         M("purchase_orders", ["vendor_id"], "input_only",
           "distinct vendors per raw material would show single-vendor items; whether other sources EXIST is not in the data"),
         M("purchase_order_lines", ["rm_code", "po_id"], "input_only", "joins a raw material to the POs and vendors that bought it")]},

    {"id": "SoleSourcing", "label": "Sole sourcing", "kind": "concept",
     "summary": "Only one supplier or source of supply is available for the item. Walden says this is often confused with "
                "single sourcing.",
     "not_covered_note": "Whether only one source EXISTS for an item cannot be read from the CSVs, so no data field is linked.",
     "passages": [
         W(57, "Sole sourcing is when only one supplier or source of supply is available for the commodity or product that the company needs.")]},

    {"id": "Risk_SingleSource", "label": "Risk named by the book: dependence on one source", "kind": "risk",
     "support": "RISK_ONLY",
     "summary": "Walden names the risk of single sourcing (all eggs in one basket; capacity may be missing if forced to switch).",
     "not_covered_note": "No passage recommends a second source, a dual source or a back-up supplier. The book names the "
                         "risk; it does not tell this factory to add a source.",
     "passages": [
         W(57, "The biggest disadvantage of single sourcing is putting all of your eggs in one basket."),
         W(57, "the company may find out that the capacity is not there to meet the needs for manufacturing")],
     "absent": [{"source": "walden", "terms": ["second source", "dual source", r"back-?up (supplier|source)", "secondary (supplier|source)"]}]},

    {"id": "FewerSuppliersView", "label": "Book view: fewer suppliers, long-term relationships", "kind": "concept",
     "summary": "Walden (via Deming and JIT) favours long-term relationships with fewer suppliers. This points the opposite "
                "way to adding a supplier.",
     "passages": [
         W(258, "Minimize the number of suppliers."),
         W(258, "long-term relationships with fewer suppliers will help to bring the supplier into the manufacture of the products")]},

    {"id": "Risk_FewerSuppliers", "label": "Risk named by the book: loss of supply with fewer suppliers", "kind": "risk",
     "support": "RISK_ONLY",
     "summary": "Walden names the downside of fewer suppliers: loss of supply if one has financial problems or fails.",
     "not_covered_note": "A risk statement. It does not recommend adding a supplier.",
     "passages": [W(456, "The downside of fewer suppliers is the loss of supply if one of your suppliers has financial problems or goes out of business.")]},

    {"id": "Procurement", "label": "Procurement / sourcing", "kind": "concept",
     "summary": "Source in SCOR is procurement and sourcing (and quality); procurement managers buy the right amounts for production.",
     "passages": [
         W(235, "Source in the SCOR Model is anything that involves the procurement, sourcing and for our discussions will include quality."),
         W(376, "The procurement/acquisition managers have to purchase the right amounts of inventories to meet the production requirements and finished goods requirements")]},

    {"id": "PurchaseApproval", "label": "Purchase approval", "kind": "concept", "support": "NOT_COVERED",
     "summary": "No source describes who approves a purchase order, approval limits or timing. Odoo's RFQ page says the "
                "vendor approves the RFQ and the PO is then confirmed; it names no internal approval step.",
     "not_covered_note": "Walden and Odoo describe no purchase-order approval workflow (Walden p.57's USD 10,000 competitive-bid "
                         "rule is a US government rule, not an internal approval). Whether purchase_orders.approved_at equals "
                         "Odoo's Confirmation Date is not established by any source.",
     "passages": [
         O("purchase/manage_deals/rfq.rst", 13, 14, "once the vendor approves the RFQ, the purchase order (PO) is confirmed", label="PARTIAL"),
         O("purchase/manage_deals/rfq.rst", 195, 195, "Clicking Confirm Order directly transforms the RFQ into an active PO.", label="PARTIAL")],
     "measured_by": [
         M("purchase_orders", ["created_at", "approved_at", "status", "buyer_id"], "variant",
           "the factory's recorded approval timestamp and status; the docs do not say what event approved_at records")],
     "absent": [{"source": "walden", "terms": ["purchase approval", "approval limit", "order approval"]},
                {"source": "odoo", "terms": ["purchase order approval", "order approval"]}]},

    {"id": "OnTimeDelivery", "label": "On-time delivery (customer view)", "kind": "concept",
     "summary": "Walden lists on-time delivery as a customer-service measure for shipments sent to customers.",
     "not_covered_note": "Stated for outbound shipments to customers. Walden gives no inbound-supplier equivalent, so no "
                         "supplier data field is linked.",
     "passages": [W(369, "How often does the shipment arrive when promised?", label="PARTIAL")]},

    # ------------------------------------------------------------------ receiving and inspection
    {"id": "GoodsReceiptAndInspection", "label": "Goods receipt and inspection", "kind": "concept",
     "summary": "Counting and identifying items at the receiving dock before putaway; inventory control starts there. "
                "Walden describes warehouse receiving, not a gate entry or GRN document.",
     "not_covered_note": "Neither Walden nor Odoo mentions 'gate entry' or a GRN; the order of gate entry, GRN and inspection "
                         "in the factory data is not fixed by any source.",
     "passages": [
         W(408, "Proper inventory control starts at the receiving dock."),
         W(355, "If the items coming into the facility are properly identified at the receiving docks and put in the proper location then the right item will be in the right location in the right quantity when a customer orders that item.", label="PARTIAL")],
     "measured_by": [
         M("receipts", ["gate_date", "grn_date", "qty"], "variant", "the factory's receipt records: gate entry, goods receipt and quantity"),
         M("quality_checks", ["checked_at", "qty_passed", "qty_rejected"], "variant", "inspection result per receipt (counts passed and rejected)")],
     "absent": [{"source": "walden", "terms": ["gate entry", r"\bGRN\b"]}, {"source": "odoo", "terms": ["gate entry", r"\bGRN\b", "goods receipt"]}]},

    {"id": "IncomingQualityCheck", "label": "Incoming quality check (IQC)", "kind": "concept",
     "summary": "The pack's abbreviation for checking goods when they arrive. Walden does not use the term; it describes mass "
                "inspection and one company that inspects every item from a supplier because of quality problems.",
     "not_covered_note": "Walden uses neither 'incoming inspection' nor 'IQC'. No source gives a sampling plan or a rejection-"
                         "reason field for this factory.",
     "passages": [
         A(200, 200, "IQC incoming quality check"),
         W(258, "there is a company in Missouri that knows that it has to inspect every product from one of its Asian suppliers because of quality problems", label="PARTIAL"),
         O(f"{RECV}/receipts_three_steps.rst", 5, 6, "Some companies require a quality control process before receiving goods from suppliers.", label="PARTIAL")],
     "measured_by": [
         M("quality_checks", ["receipt_id", "checked_at", "qty_passed", "qty_rejected", "checked_by"], "variant",
           "one row per checked receipt with counts passed and rejected; the CSV does not say it is the IQC table")],
     "absent": [{"source": "walden", "terms": ["incoming inspection", "incoming quality", r"\bIQC\b"]}]},

    {"id": "MassInspectionView", "label": "Book view: do not rely on mass inspection", "kind": "concept",
     "summary": "Deming's third point (via Walden): get rid of mass inspections; inspection finds problems but does not make quality.",
     "passages": [
         W(257, "Get rid of mass inspections."),
         W(258, "The testing and inspections do not improve the quality of the product; they simply identify the problems with the products before the items reach the consumer.")]},

    # ------------------------------------------------------------------ BOM, MRP, MPS
    {"id": "BillOfMaterials", "label": "Bill of materials (BOM)", "kind": "concept",
     "summary": "The list of components, with the quantity of each needed to make one item.",
     "not_covered_note": "Walden does not describe BOM approval status or versions; bom_status and bom_version are factory fields.",
     "passages": [
         W(316, "This list of components is known as the Bill of Material (BOM)."),
         W(317, "A BOM specifies the quantity required to make one item"),
         W(271, "The Bill of Materials is the component list or ingredient listing for a product.")],
     "measured_by": [M("bom", ["fg_code", "rm_code", "qty_per_fg", "bom_version", "bom_status"], "exact",
                       "one row per finished-good / raw-material pair with quantity per finished good")]},

    {"id": "MaterialRequirementsPlanning", "label": "Material requirements planning (MRP)", "kind": "concept",
     "summary": "Uses BOM data, inventory data and the master production schedule to work out what to order, how much and when.",
     "not_covered_note": "The factory data holds no MRP run, no lot-size rule and no netting result; MRP is only a method here.",
     "passages": [
         W(269, "A set of techniques that uses bill of material data, inventory data, and the master production schedule to calculate requirements for materials."),
         W(270, "MRP is a system that has been around since the early 1960s that assists planners to answer the manufacturing and inventory questions of what needs to be ordered, how much needs to be ordered and when to place the orders."),
         W(277, "using the Bill of Material as the foundation for how many of an item are needed", label="PARTIAL")],
     "measured_by": [
         M("bom", ["qty_per_fg"], "input_only", "requirement per raw material = planned_qty x qty_per_fg"),
         M("production_plan", ["planned_qty", "build_date", "fg_code"], "input_only", "the demand side (planned builds)"),
         M("inventory_snapshots", ["qty_usable"], "input_only", "the on-hand side that MRP nets out")]},

    {"id": "MasterProductionSchedule", "label": "Master production schedule (MPS)", "kind": "concept",
     "summary": "The anticipated build schedule: what the company plans to produce, in configurations, quantities and dates.",
     "not_covered_note": "Walden has no draft or final plan status; plan_status is a factory field.",
     "passages": [
         W(270, "It represents what the company plans to produce, expressed in specific configurations, quantities, and dates."),
         W(270, "It is imperative to success to ensure that the MPS is doable.", label="PARTIAL")],
     "measured_by": [M("production_plan", ["plan_version", "plan_status", "build_date", "fg_code", "planned_qty"], "variant",
                       "the factory's production plan lines; the book's MPS is the concept these lines resemble")]},

    {"id": "BomExplosionAndNetting", "label": "BOM explosion and netting", "kind": "concept",
     "summary": "MRP sub-processes: take the BOM to its lowest level, then net what is on hand against what is needed.",
     "passages": [
         W(272, "This sounds dangerous but really is nothing more than taking the Bill of Materials to the lowest level possible."),
         W(272, "the delta between what we have and what we need to produce the numbers in the MPS")]},

    # ------------------------------------------------------------------ Taylor
    {"id": "Taylor_PlanningDepartment", "label": "Taylor: planning department and planning ahead", "kind": "concept",
     "summary": "Taylor's scientific management puts planning in a separate planning room and plans each workman's day ahead.",
     "not_covered_note": "Taylor has no passage on lead time, safety stock, suppliers, purchasing, inventory or a bill of "
                         "materials; it is historical labour-management theory.",
     "passages": [T(896, 897, "The man in the planning room, whose specialty under scientific management is planning ahead"),
                  T(910, 911, "The work of every workman is fully planned out by the management at least one day in advance", label="PARTIAL")],
     "absent": [{"source": "taylor", "terms": ["lead time", "safety stock", "supplier", "purchas", "inventory", "bill of material", "reorder", "vendor"]}]},

    {"id": "Taylor_OverInspection", "label": "Taylor: over-inspection", "kind": "concept",
     "summary": "Taylor's account of checking the inspectors' own work. A historical idea about workers, not a rule for "
                "supplier quality.",
     "passages": [T(2248, 2249, "This was accomplished through what is known as over-inspection.")]},

    # ------------------------------------------------------------------ Odoo 18 (system documentation)
    {"id": "Odoo_ReorderingRule", "label": "Odoo: reordering rule (min / max)", "kind": "concept",
     "summary": "Odoo keeps forecasted stock between a Min and a Max and creates an RFQ or MO when forecast falls below Min.",
     "not_covered_note": "Odoo's reordering-rule pages do not use the terms 'reorder point' or 'safety stock'. How Odoo is "
                         "configured in this factory is not stated by any source.",
     "passages": [
         O(f"{REPL}/reordering_rules.rst", 17, 19, "Reordering rules are used to keep forecasted stock levels above a certain threshold without exceeding a specified upper limit."),
         O(f"{REPL}/reordering_rules.rst", 111, 113, "When forecasted stock falls below this number, a replenishment order for the product is created."),
         O("purchase/products/reordering.rst", 5, 8, "It also helps buffer against supply chain disruptions and unexpected spikes in demand.", label="PARTIAL")],
     "absent": [{"source": "odoo", "files": [f"{REPL}/reordering_rules.rst", "purchase/products/reordering.rst"],
                 "terms": ["safety stock", "reorder point"]}]},

    {"id": "Odoo_MPSSafetyStockTarget", "label": "Odoo: MPS Safety Stock Target", "kind": "concept",
     "summary": "In Odoo's Master Production Schedule, a per-product target for the minimum quantity available in all periods.",
     "not_covered_note": "The only Odoo page that uses 'safety stock' is the MPS page. It gives a replenishment relation, not a "
                         "way to size the target.",
     "passages": [O("manufacturing/workflows/use_mps.rst", 188, 189, "Safety Stock Target: Specify the minimum quantity of the product to be available across all time periods."),
                  O("manufacturing/workflows/use_mps.rst", 197, 198, "By default, the MPS suggests the replenishment quantity needed to reach the Safety Stock Target", label="PARTIAL")]},

    {"id": "Odoo_MasterProductionSchedule", "label": "Odoo: master production schedule", "kind": "concept",
     "summary": "Odoo's MPS plans long-term replenishment against an adjustable forecast and only suggests orders.",
     "not_covered_note": "The Odoo MPS page has no draft or final plan status.",
     "passages": [
         O("manufacturing/workflows/use_mps.rst", 16, 18, "the Master Production Schedule (MPS) is used to plan long-term replenishment for products against a manually-adjustable demand forecast"),
         O("manufacturing/workflows/use_mps.rst", 26, 29, "Adding a product to the MPS does not automatically create a purchase or manufacturing order for it.")]},

    {"id": "Odoo_VendorLeadTime", "label": "Odoo: vendor lead time (Delivery Lead Time)", "kind": "concept",
     "summary": "A per-vendor number of days on the product's vendor pricelist; Expected Arrival = Order Deadline + Vendor Lead Time.",
     "not_covered_note": "Odoo computes the expected arrival from this number; the factory's promised_date is a stored date "
                         "per PO line, and no CSV field stores a vendor lead time.",
     "passages": [
         O("purchase/products/pricelist.rst", 155, 156, "Number of days before receiving the product after confirming a purchase order."),
         O(LEADT, 167, 168, "Arrival date of the products. Calculated by Order Deadline + Vendor Lead Time"),
         O(LEADT, 243, 244, "A PO is marked late if the Expected Arrival date has passed", label="PARTIAL")]},

    {"id": "Odoo_PurchaseSecurityLeadTime", "label": "Odoo: purchase security lead time", "kind": "concept",
     "summary": "A global time buffer that moves a PO's order deadline earlier. A buffer of days, not of stock.",
     "passages": [O(LEADT, 40, 42, "Purchase security lead time: advances the order deadline on a PO (Purchase Order) by a specified number of days.")]},

    {"id": "Odoo_RequestForQuotation", "label": "Odoo: request for quotation (RFQ)", "kind": "concept",
     "summary": "A document sent to vendors requesting a price; in Odoo, once the vendor approves it the PO is confirmed.",
     "passages": [O("purchase/manage_deals/rfq.rst", 13, 14, "RFQs are documents companies send to vendors requesting product pricing.")]},

    {"id": "Odoo_ConfirmOrder", "label": "Odoo: Confirm Order (RFQ becomes PO)", "kind": "concept",
     "summary": "Confirm Order turns an RFQ into a PO; the date field becomes Confirmation Date; with Inventory installed a "
                "receipt is created.",
     "not_covered_note": "Odoo's purchase pages describe no separate approval step and no field called approved_at. Which Odoo "
                         "event purchase_orders.approved_at records is not established.",
     "passages": [
         O("purchase/manage_deals/rfq.rst", 195, 195, "Clicking Confirm Order directly transforms the RFQ into an active PO."),
         O("purchase/manage_deals/rfq.rst", 204, 205, "On the new PO, the Order Deadline field changes to Confirmation Date, which displays the date and time the user confirmed the order."),
         O("purchase/manage_deals/rfq.rst", 216, 217, "confirming a PO automatically creates a receipt document, with the product information and expected arrival dates automatically populated.")]},

    {"id": "Odoo_ReceiptValidation", "label": "Odoo: validating a receipt", "kind": "concept",
     "summary": "In a one-step receipt, clicking Validate moves the receipt to Done; the PO line's Received quantity then matches.",
     "not_covered_note": "No Odoo page here describes a gate entry or a GRN document.",
     "passages": [O(f"{RECV}/receipts_delivery_one_step.rst", 82, 84, "To receive the products, click Validate. Once validated, the receipt moves to the Done stage.")]},

    {"id": "Odoo_ThreeStepReceipt", "label": "Odoo: three-step receipt (input, quality, stock)", "kind": "concept",
     "summary": "Goods are received in an input area, inspected in a quality area, and only then moved into stock.",
     "passages": [O(f"{RECV}/receipts_three_steps.rst", 8, 11, "products are received in an input area, then transferred to a quality area for inspection. Products that pass the quality inspection are then transferred into stock.")]},

    {"id": "Odoo_QualityCheck", "label": "Odoo: quality check (pass or fail)", "kind": "concept",
     "summary": "A manual inspection that the user passes or fails, optionally created by a quality control point.",
     "not_covered_note": "Odoo records Pass or Fail per check; the factory records counts passed and rejected per receipt. The "
                         "two shapes differ.",
     "passages": [
         O(f"{QM}/quality_checks.rst", 9, 10, "Quality checks are manual inspections conducted by employees, and are used to ensure the quality of products."),
         O(f"{QM}/quality_checks.rst", 70, 71, "click the Pass button at the top left of the screen if the check passes, or the Fail button if the check fails.", label="PARTIAL")],
     "measured_by": [M("quality_checks", ["qty_passed", "qty_rejected"], "variant",
                       "the factory's counts per receipt; Odoo's Pass or Fail per check is a different shape")]},

    {"id": "Odoo_QualityControlPoint", "label": "Odoo: quality control point", "kind": "concept",
     "summary": "A rule that creates quality checks automatically at set intervals for chosen operations and products.",
     "passages": [O(f"{QM}/quality_control_points.rst", 11, 13, "used to automatically create quality checks at predetermined intervals")]},

    {"id": "Odoo_BillOfMaterials", "label": "Odoo: bill of materials (BoM)", "kind": "concept",
     "summary": "Documents the components and quantities needed to produce or repair a product.",
     "not_covered_note": "The Odoo BoM pages have no pending or approved BoM status; approval belongs to PLM change orders.",
     "passages": [O("manufacturing/basic_setup/bill_configuration.rst", 9, 10, "A bill of materials (or BoM for short) documents specific components, along with their respective quantities, that are needed to produce or repair a product.")],
     "measured_by": [M("bom", ["fg_code", "rm_code", "qty_per_fg"], "variant",
                       "the factory's BOM rows; whether the factory's data comes from an Odoo BoM is not stated")]},

    {"id": "Odoo_PurchaseAnalysis", "label": "Odoo: Purchase Analysis (Days to Confirm, Days to Receive)", "kind": "concept",
     "summary": "A report with measures Days to Confirm and Days to Receive that the docs say help assess supplier performance.",
     "not_covered_note": "Days to Receive in Odoo starts at the order, not at the pack's PO approval; no definition of 'supplier "
                         "performance' beyond these measures.",
     "passages": [
         O("purchase/advanced/analyze.rst", 34, 35, "Days to Confirm: The number of days it takes to confirm a PO."),
         O("purchase/advanced/analyze.rst", 35, 36, "Days to Receive: The number of days it takes to receive the products in a PO."),
         O("purchase/advanced/procurement_expenses_report.rst", 92, 92, "Days to Confirm and Days to Receive: used to assess supplier performance", label="PARTIAL")]},
]

# RELATED_CONCEPT: only where a source text connects the two. (src, relation_type, dst, passage, note)
# relation_type: specializes | informs | mitigated_by | risk_of
RELATIONS: list[tuple] = [
    ("OperationalLeadTime", "specializes", "LeadTime",
     A(200, 200, "Lead time (in this pack) days from PO approval to gate entry", label="PARTIAL"),
     "Design relation (ontology 8.4): the assignment gives its own definition of lead time and does not mention Walden."),
    ("LeadTime", "informs", "ReorderPoint", W(398, "ROP = (D x LT) + SS (if safety stock is used)"), None),
    ("SafetyStock", "informs", "ReorderPoint", W(398, "ROP = (D x LT) + SS (if safety stock is used)"), None),
    ("LeadTime", "informs", "MaterialRequirementsPlanning",
     W(271, "Included in the file for the items on the Bill of Materials is the lead time (time from placing the order until the order is received) for each component of the product."), None),
    ("BillOfMaterials", "informs", "MaterialRequirementsPlanning",
     W(269, "A set of techniques that uses bill of material data, inventory data, and the master production schedule to calculate requirements for materials."), None),
    ("MasterProductionSchedule", "informs", "MaterialRequirementsPlanning",
     W(269, "A set of techniques that uses bill of material data, inventory data, and the master production schedule to calculate requirements for materials."), None),
    ("BomExplosionAndNetting", "informs", "MaterialRequirementsPlanning", W(272, "MRP consists of the following sub-processes"), None),
    ("TimePhasing", "informs", "MaterialRequirementsPlanning", W(272, "MRP consists of the following sub-processes"), None),
    ("MasterProductionSchedule", "informs", "DependentDemand",
     W(398, "the inventory level of a dependent demand item is dictated by the Master Production Schedule"), None),
    ("SupplierVariability", "mitigated_by", "Rec_SafetyStock",
     W(404, "to prevent against increased demands or lead times, longer than normal replenishment times or variability in demands for a product", label="PARTIAL"),
     "Walden ties safety stock to longer-than-normal replenishment times and demand variability; it does not mention suppliers here."),
    ("SupplierVariability", "mitigated_by", "Rec_SupplierCollaboration",
     W(55, "collaborate with suppliers to share information to reduce the variability in the supply chain"), None),
    ("Risk_SingleSource", "risk_of", "SingleSourcing",
     W(57, "The biggest disadvantage of single sourcing is putting all of your eggs in one basket."), None),
    ("Risk_FewerSuppliers", "risk_of", "FewerSuppliersView",
     W(456, "The downside of fewer suppliers is the loss of supply if one of your suppliers has financial problems or goes out of business."), None),
    # Odoo documentation links (each from the page text itself)
    ("Odoo_ReorderingRule", "informs", "Odoo_RequestForQuotation",
     O("purchase/products/reordering.rst", 12, 13, "reordering rules, that trigger a RFQ (Request for Quotation) each time the forecasted stock quantities fall below the minimum"), None),
    ("Odoo_VendorLeadTime", "informs", "Odoo_RequestForQuotation",
     O(LEADT, 167, 168, "Arrival date of the products. Calculated by Order Deadline + Vendor Lead Time"), None),
    ("Odoo_RequestForQuotation", "informs", "Odoo_ConfirmOrder",
     O("purchase/manage_deals/rfq.rst", 195, 195, "Clicking Confirm Order directly transforms the RFQ into an active PO."), None),
    ("Odoo_ConfirmOrder", "informs", "Odoo_ReceiptValidation",
     O("purchase/manage_deals/rfq.rst", 216, 217, "confirming a PO automatically creates a receipt document"), None),
    ("Odoo_ThreeStepReceipt", "informs", "Odoo_QualityCheck",
     O(f"{RECV}/receipts_three_steps.rst", 8, 10, "transferred to a quality area for inspection"), None),
    ("Odoo_QualityControlPoint", "informs", "Odoo_QualityCheck",
     O(f"{QM}/quality_control_points.rst", 11, 13, "used to automatically create quality checks at predetermined intervals"), None),
    ("Odoo_MPSSafetyStockTarget", "informs", "Odoo_MasterProductionSchedule",
     O("manufacturing/workflows/use_mps.rst", 197, 198, "By default, the MPS suggests the replenishment quantity needed to reach the Safety Stock Target"), None),
]
