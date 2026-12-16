-- Rollback for 103_bid_product_limits.sql
DROP TRIGGER IF EXISTS trg_guard_bid_product_limits ON marketplace.bid;
DROP TRIGGER IF EXISTS trg_guard_bid_allocation_product_limits ON marketplace.bid_allocation;
DROP FUNCTION IF EXISTS marketplace.guard_bid_product_limits();
DROP FUNCTION IF EXISTS marketplace.guard_bid_allocation_product_limits();
DROP FUNCTION IF EXISTS marketplace.bid_limit_problem(uuid, uuid, numeric, numeric, integer);
