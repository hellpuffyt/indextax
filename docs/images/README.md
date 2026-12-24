# How the pictures were made

`tools/screenshots.py` runs the commands below with the files in `examples/` and draws what they printed.
Only the progress messages on standard error are left out.

```sh
pip install . pillow==12.0.0
python tools/screenshots.py
```

It needs macOS, because it uses the system font Menlo. The pictures in this repository were made with
Postgres 18.6. The numbers can differ by a few bytes in another run.

| Picture | Command |
|---|---|
| `orders-*.png`, `social-preview.png` (table only) | `indextax orders.sql touch.sql` |
| `brin-*.png` | `sed 's/orders (updated_at)/orders using brin (updated_at)/' orders.sql > brin.sql`, then `indextax brin.sql touch.sql` |
