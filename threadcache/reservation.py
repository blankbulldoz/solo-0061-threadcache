def page_count(tokens, page_size):
    return (tokens + page_size - 1) // page_size


class Reservations:
    def __init__(self):
        self.by_owner = {}

    def size(self):
        return sum(self.by_owner.values())

    def start(self, owner, pages):
        self.by_owner[owner] = pages

    def consume(self, owner):
        assert self.by_owner[owner] > 0, 'request exhausted its preapproved page allowance'
        self.by_owner[owner] -= 1

    def release(self, owner):
        return self.by_owner.pop(owner, 0)
