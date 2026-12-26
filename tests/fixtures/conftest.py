# The fixture repositories hold their own test suites (some fail on purpose): they are data
# for MigrationPilot's tests, run in the sandbox, never by this project's pytest.
collect_ignore = ["repos"]
