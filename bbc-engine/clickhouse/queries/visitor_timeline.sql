-- One visitor's events in time order: the engine's visit features and the agent's view of the visitor.
-- It reads through the projection by_visitor. The setting makes the query fail if it asks for a column the
-- projection does not hold, instead of silently reading the whole table (README, part 2.2).
-- param visitor = 0190a5d2-7c4e-7000-8000-000000000001
SELECT ts, session_id, event, page, pos, source, medium, device, country, ab, route_from, route_to, cabin, passengers
FROM bbc.events
WHERE visitor_id = {visitor:UUID}
ORDER BY ts
SETTINGS force_optimize_projection_name = 'by_visitor'
