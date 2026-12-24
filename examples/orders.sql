-- An orders table with the indexes that such tables tend to collect.
create table orders (
  id bigint primary key,
  customer_id int not null,
  status text not null,
  note text not null,
  updated_at timestamptz not null default now()
);
insert into orders
select n, n % 5000, 'paid', repeat('x', 80), now() - n * interval '1 minute'
from generate_series(1, 50000) n;

create index orders_customer on orders (customer_id);
create index orders_status on orders (status);
create index orders_updated on orders (updated_at);
create index orders_customer_updated on orders (customer_id, updated_at);
