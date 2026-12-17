WITH
pending_purchase_order_item AS (
    SELECT name AS purchase_order_item,
           parent AS purchase_order,
           item_code,
           qty
    FROM `tabPurchase Order Item`
    WHERE docstatus = 1
      AND item_code = %s
    UNION ALL
    SELECT po_detail AS purchase_order_item,
           purchase_order,
           item_code,
           qty * -1 AS qty
    FROM `tabPurchase Invoice Item`
    WHERE docstatus = 1
      AND item_code = %s
      AND purchase_order IS NOT NULL
      AND purchase_order != ''
)
    SELECT ppoi.purchase_order_item,
           ppoi.purchase_order,
           po.supplier,
           po.order_confirmation_no,
           po.order_confirmation_date,
           ppoi.item_code,
           i.item_name,
           i.brand,
           poi.rate AS rate,
           sum(ppoi.qty) AS remaining_qty
    FROM pending_purchase_order_item ppoi
    INNER JOIN `tabPurchase Order` po ON ppoi.purchase_order = po.name
    INNER JOIN `tabPurchase Order Item` poi ON ppoi.purchase_order_item = poi.name
    INNER JOIN `tabItem` i ON ppoi.item_code = i.name
    WHERE po.docstatus = 1
      AND poi.docstatus = 1
      AND po.status != 'Closed'
      AND po.closed = 0
      AND poi.item_code = %s
    GROUP BY ppoi.purchase_order_item, ppoi.purchase_order, ppoi.item_code, po.order_confirmation_date, po.order_confirmation_no
    HAVING sum(ppoi.qty) > 0
    ORDER BY ppoi.item_code, po.order_confirmation_date, po.order_confirmation_no
