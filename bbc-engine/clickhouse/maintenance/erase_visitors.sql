-- Erasing visitors (the right to erasure): every row of each, from the table and its projection, then off the disk.
-- Once a day, the day's requests together: one mutation rewrites every part that holds any of them, so ten visitors
-- cost about what one does (README, part 6.2). A lightweight DELETE only hides rows until a merge, and the TTL keeps
-- a row up to a month past its 13: neither is an erasure.
-- As bbc_admin: bbc_engine may only insert and read. When it returns (mutations_sync = 2), no query sees the rows:
-- the proof is 0 rows from both queries below. The disk still holds them in the parts the mutation replaced, until
-- the server deletes those (8 to 13 minutes): erased_parts_left.sql gives 0 parts then, and only then is the erasure
-- off the disk (CodeRabbit #321). CI runs the procedure on the server's image (tests/check_server.py,
-- check_maintenance): the rows gone from queries, and the replaced parts still there right after.
-- param visitors = ['0190a5d2-7c4e-7000-8000-0000000000aa']
ALTER TABLE bbc.events DELETE WHERE visitor_id IN {visitors:Array(UUID)} SETTINGS mutations_sync = 2;

-- The proof: none left, read from the table and through the projection the timeline uses.
-- SELECT count() FROM bbc.events WHERE visitor_id IN {visitors:Array(UUID)};
-- SELECT count() FROM bbc.events WHERE visitor_id IN {visitors:Array(UUID)}
--     SETTINGS force_optimize_projection_name = 'by_visitor';
