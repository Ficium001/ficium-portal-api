.PHONY: test test-integration lint typecheck

# Run the full unit test suite (no DB needed)
test:
	pytest tests/test_health.py -v

# The suites that write, on throwaway local databases (tests/INTEGRATION_SETUP.md).
# Usage: PORTAL_DB_DSN=... APP_DB_DSN=... make test-integration
test-integration:
	python scripts/require_ran.py tests/test_integration.py tests/test_golden_path.py \
	  tests/test_golden_path_two_sides.py -v --tb=short

lint:
	ruff check app tests

typecheck:
	mypy app
