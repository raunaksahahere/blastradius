CREATE TABLE customers (
    id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email text NOT NULL
);
CREATE TABLE orders (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL REFERENCES customers (id),
    total_cents bigint NOT NULL
);
CREATE TABLE products (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL
);

INSERT INTO customers (email) SELECT 'user' || i || '@example.com' FROM generate_series(1, 1000) i;
INSERT INTO orders (customer_id, total_cents)
    SELECT 1 + i % 1000, (i * 37) % 10000 FROM generate_series(1, 20000) i;
INSERT INTO products (name) SELECT 'product ' || i FROM generate_series(1, 100) i;
ANALYZE;
