import logging

# Keep test output quiet; assertLogs still captures records.
logging.getLogger().addHandler(logging.NullHandler())
