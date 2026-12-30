"""Transport, boarding and library fine charges on learners' fee balances.

A charge is remembered here and added to that term's balance brought in. Carrying balances
forward rewrites those rows, so it calls reapply_charges() afterwards and nothing is lost."""

CATEGORY = {"transport": "Transport", "boarding": "Boarding", "fine": "Library fines"}


def ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS ops_charges (school_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE, fee_category_id INTEGER NOT NULL
        REFERENCES fee_categories(id), source TEXT NOT NULL, term TEXT NOT NULL, year INTEGER NOT NULL,
        amount NUMERIC(10,2) NOT NULL, created_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (school_id, student_id, source, term, year));""")


def charge(cur, school_id, student_id, kind, source, term, year, amount):
    """Adds a charge once. Returns False if this one was already billed. Needs a dict cursor."""
    ensure(cur)
    cur.execute("INSERT INTO fee_categories (school_id, name) VALUES (%s, %s) ON CONFLICT (school_id, name) DO NOTHING;", (school_id, CATEGORY[kind]))
    cur.execute("SELECT id FROM fee_categories WHERE school_id = %s AND name = %s;", (school_id, CATEGORY[kind]))
    category = cur.fetchone()["id"]
    cur.execute("""INSERT INTO ops_charges (school_id, student_id, fee_category_id, source, term, year, amount)
        VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING;""", (school_id, student_id, category, source, term, year, amount))
    if not cur.rowcount:
        return False
    cur.execute("""INSERT INTO fee_opening_balances (school_id, student_id, fee_category_id, term, year, amount, note)
        VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (school_id, student_id, fee_category_id, term, year)
        DO UPDATE SET amount = fee_opening_balances.amount + EXCLUDED.amount, updated_at = NOW();""",
                (school_id, student_id, category, term, year, amount, CATEGORY[kind] + " charge"))
    return True


def reapply_charges(cur, school_id, term, year):
    """Run only straight after a carry forward has rewritten this term's rows."""
    ensure(cur)
    cur.execute("""INSERT INTO fee_opening_balances (school_id, student_id, fee_category_id, term, year, amount, note)
        SELECT school_id, student_id, fee_category_id, term, year, SUM(amount), 'Operations charges' FROM ops_charges
        WHERE school_id = %s AND term = %s AND year = %s GROUP BY 1, 2, 3, 4, 5
        ON CONFLICT (school_id, student_id, fee_category_id, term, year)
        DO UPDATE SET amount = fee_opening_balances.amount + EXCLUDED.amount, updated_at = NOW();""", (school_id, term, year))
