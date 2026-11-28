"""Tiny fixture for the mutation self-test (known outcomes)."""

# add(): the `a + b` mutant (`a - b`) is killed by test_add.
def add(a, b):
    return a + b


# cap(): the `value > 10` -> `value >= 10` boundary mutant survives the
# current tests on purpose — the self-test requires >=1 survivor.
def cap(value):
    if value > 10:
        return 10
    return value
