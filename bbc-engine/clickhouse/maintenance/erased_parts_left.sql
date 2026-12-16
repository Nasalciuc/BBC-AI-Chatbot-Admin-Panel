-- After erase_visitors.sql: the parts the erasure has not been through that are still on disk, the rows in them, and
-- their names. The mutation writes new parts without the visitors; the parts it replaced stay on disk, inactive,
-- until the server deletes them: old_parts_lifetime (480 s by default, this server keeps the default), then its next
-- cleanup (every 30 s to 5 min), and longer while a query still reads one. A part is from before the erasure when its
-- data_version is below the block number the erasure took, whenever the part was written: an earlier mutation still
-- running when the erasure was sent writes parts after it, and the erasure then replaces those too (CodeRabbit #321;
-- README, part 6.2, measured). 0 parts: the erased rows are off the disk too. Run it a quarter of an hour after the
-- ALTER; right after it, it lists every part the ALTER replaced (CI checks that against the replaced parts read
-- from system.parts by name, which part_log must list too).
-- With no erasure left in system.mutations it fails, never answers 0: the server keeps only the last 100 finished
-- mutations (finished_mutations_to_keep, the default here), so after 100 later ones the erasure's entry is gone, and
-- with it the block number to compare with, while a long read may still hold a replaced part (CodeRabbit #321).
-- An erasure is the mutation erase_visitors.sql sends, a DELETE whose condition starts with the visitor_id column
-- (system.mutations keeps it as "(DELETE WHERE visitor_id IN ...)"). Nothing else counts as one, so nothing else
-- can make this answer 0: not an UPDATE that names visitor_id in its WHERE, nor a DELETE by another column
-- (CodeRabbit #321). An erasure written another way, by hand, is not found either: the file then fails, as with none.
-- As bbc_admin (SELECT on system.*).
SELECT count() AS parts_left, sum(rows) AS rows_in_them, groupArray(name) AS parts
FROM system.parts
WHERE database = 'bbc' AND table = 'events' AND NOT active
    AND data_version < (
        SELECT max(block_numbers.number[1])
            + throwIf(count() = 0, 'erased_parts_left: no erasure left in system.mutations to compare with (the server keeps the last 100 finished), so it cannot say what is left on disk')
        FROM system.mutations
        WHERE database = 'bbc' AND table = 'events' AND match(command, '^[(]?DELETE WHERE visitor_id[^a-zA-Z0-9_]'))
