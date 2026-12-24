\set id random(1, 50000)
update orders set note = md5(note), updated_at = clock_timestamp() where id = :id;
