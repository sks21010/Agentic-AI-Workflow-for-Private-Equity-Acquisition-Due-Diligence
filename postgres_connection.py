import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

# Load environment variables from the project root
load_dotenv(Path(__file__).resolve().parent / ".env")


def get_connection(tier: str):
    """
    Establish a PostgreSQL connection using
    the appropriate agent's credentials.

    Tier A: Read/write access
    Tier B: Read-only access
    """

    tier = tier.upper()

    if tier not in ("A", "B"):
        raise ValueError("Tier must be A or B.")

    return psycopg.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "diligence_db"),
        user=os.environ[f"TIER_{tier}_DB_USER"],
        password=os.environ[f"TIER_{tier}_DB_PASSWORD"],
        connect_timeout=10
    )


def test_connection(tier: str):
    """Verify connectivity and authenticated role."""

    with get_connection(tier) as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    current_database(),
                    current_user,
                    current_setting('transaction_read_only');
            """)

            database, user, read_only = cursor.fetchone()

            print(f"Tier {tier}: Connection successful")
            print(f"Database: {database}")
            print(f"User: {user}")
            print(f"Read-only: {read_only}")
            print()


if __name__ == "__main__":
    test_connection("A")
    test_connection("B")