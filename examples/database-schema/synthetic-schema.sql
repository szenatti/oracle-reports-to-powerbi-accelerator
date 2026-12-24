CREATE TABLE synthetic.synthetic_orders (
  order_id NUMBER PRIMARY KEY,
  customer_id NUMBER NOT NULL,
  order_status VARCHAR2(20),
  amount NUMBER(12, 2)
);

CREATE TABLE synthetic.synthetic_order_lines (
  order_id NUMBER NOT NULL,
  line_number NUMBER NOT NULL,
  amount NUMBER(12, 2)
);

CREATE TABLE synthetic.synthetic_statuses (
  status_name VARCHAR2(20) PRIMARY KEY
);

CREATE VIEW synthetic.synthetic_order_totals AS
SELECT order_id, SUM(amount) AS order_total
FROM synthetic.synthetic_order_lines
GROUP BY order_id;

CREATE SYNONYM synthetic.orders_syn FOR synthetic.synthetic_orders;
