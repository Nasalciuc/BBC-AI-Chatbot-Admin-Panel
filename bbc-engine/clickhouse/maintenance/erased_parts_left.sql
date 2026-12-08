-- After erase_visitors.sql: the parts from before the erasure still on disk, and the rows in them. The mutation
-- writes new parts without the visitors; the parts it replaced stay on disk, inactive, until the server deletes
-- them: old_parts_lifetime (480 s by default, this server keeps the default), then its next cleanup (every 30 s to
-- 5 min), and longer while a query still reads one. 0 parts: the erased rows are off the disk too. Run it a quarter
-- of an hour after the ALTER; right after it, it counts every part the ALTER replaced (CI checks that).
-- As bbc_admin (SELECT on system.*).
SELECT count() AS parts_left, sum(rows) AS rows_in_them
FROM system.parts
WHERE database = 'bbc' AND table = 'events' AND NOT active
    AND modification_time <= (SELECT max(create_time) FROM system.mutations WHERE database = 'bbc' AND table = 'events')
