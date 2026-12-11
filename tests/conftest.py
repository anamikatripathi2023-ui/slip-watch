import os

# Must run before any app module is imported, so settings pick up the test database.
os.environ["DATABASE_URL"] = "sqlite:///./test_shipsentinel.db"
os.environ["ADMIN_TOKEN"] = "test-admin"
os.environ.pop("ANTHROPIC_API_KEY", None)
