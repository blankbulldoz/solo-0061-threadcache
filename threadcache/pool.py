from .page import Page
from .prefix import PrefixIndex
from .reservation import Reservations, page_count


class Pool:
    def __init__(self, settings):
        self.limit = settings.pages
        self.width = settings.page_size
        self.pages = {}
        self.chains = {}
        self.index = PrefixIndex()
        self.reservations = Reservations()
        self.next_number = 1
        self.peak = 0

    def probe(self, signature, sequence):
        request = sequence.request
        hits = self.index.hits(signature, request.prompt, self.width)
        needed = page_count(len(request.prompt) + request.limit, self.width) - len(hits)
        return hits, needed

    def _idle(self, protected):
        return sorted(
            (page for page in self.pages.values() if not page.owners and page.number not in protected),
            key=lambda page: (page.last_use, page.number),
        )

    def admit(self, owner, hits, needed, tick):
        excess = len(self.pages) + self.reservations.size() + needed - self.limit
        idle = self._idle(set(hits))
        if excess > len(idle):
            return None
        evicted = []
        for page in idle[:max(0, excess)]:
            evicted.append(page.number)
            self.index.remove(page)
            del self.pages[page.number]
        self.chains[owner] = list(hits)
        self.reservations.start(owner, needed)
        for number in hits:
            page = self.pages[number]
            page.owners.add(owner)
            page.last_use = tick
        self.peak = max(self.peak, len(self.pages) + self.reservations.size())
        return evicted

    def append(self, owner, token, cell, tick, prefix=None):
        chain = self.chains[owner]
        page = self.pages[chain[-1]] if chain else None
        if page is None or len(page.cells) == self.width:
            self.reservations.consume(owner)
            page = Page(self.next_number, tick, owners={owner})
            self.pages[page.number] = page
            chain.append(page.number)
            self.next_number += 1
        page.cells.append(cell)
        page.tokens.append(token)
        page.last_use = tick
        if prefix is not None and len(page.cells) == self.width:
            signature, tokens = prefix
            self.index.add(page, signature, tokens)

    def context(self, owner):
        return [cell for number in self.chains[owner] for cell in self.pages[number].cells]

    def promote(self, owner, signature):
        """把父请求链上已经写满、尚未入索引的整页登记为可共享前缀。

        解码中产生的整页默认保持私有；分叉时父请求此前生成的完整前缀页应被分支
        按同一物理页共享，因此在分叉当步统一登记。链尾不足一页的半页保持私有。
        索引键取从链首累计到该页末尾的完整词元前缀，与预填充口径一致。
        """
        promoted = []
        cumulative = []
        for number in self.chains[owner]:
            page = self.pages[number]
            cumulative.extend(page.tokens)
            if len(page.cells) == self.width and page.prefix is None:
                key = (signature, tuple(cumulative))
                if key not in self.index.pages:
                    self.index.pages[key] = number
                    page.prefix = key
                    promoted.append(number)
        return promoted

    def demote(self, numbers):
        """撤销 promote 的登记，使分叉失败时页池回到操作前状态。"""
        for number in numbers:
            page = self.pages.get(number)
            if page is not None and page.prefix is not None:
                self.index.pages.pop(page.prefix, None)
                page.prefix = None

    def release(self, owner, tick):
        freed = []
        for number in self.chains.pop(owner, ()):
            page = self.pages[number]
            page.owners.remove(owner)
            if not page.owners and page.prefix is None:
                del self.pages[number]
                freed.append(number)
            else:
                page.last_use = tick
        return freed, self.reservations.release(owner)

    def public(self):
        return {
            'capacity': self.limit, 'page_size': self.width, 'materialized': len(self.pages),
            'reserved': self.reservations.size(), 'peak_committed': self.peak,
            'pages': [page.public() for page in self.pages.values()],
            'chains': {owner: list(path) for owner, path in self.chains.items()},
            'reservations': dict(self.reservations.by_owner),
        }
