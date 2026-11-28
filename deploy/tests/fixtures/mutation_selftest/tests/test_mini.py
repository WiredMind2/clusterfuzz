from mini import add, cap


def test_add():
    assert add(2, 3) == 5
    assert add(-1, 1) == 0


def test_cap():
    assert cap(11) == 10
    assert cap(5) == 5
