class PrefixIndex:
    def __init__(self):
        self.pages = {}

    def hits(self, signature, prompt, page_size):
        numbers = []
        for end in range(page_size, len(prompt) + 1, page_size):
            number = self.pages.get((signature, prompt[:end]))
            if number is None:
                break
            numbers.append(number)
        return numbers

    def add(self, page, signature, prefix):
        key = (signature, prefix)
        if key not in self.pages:
            self.pages[key] = page.number
            page.prefix = key

    def remove(self, page):
        if page.prefix is not None:
            del self.pages[page.prefix]
