"""Gmail 点号别名（dot trick）变体生成器。

原理：Gmail 忽略 local part 中的 "."，a.b.c@gmail.com 与 abc@gmail.com 是同一个信箱；
而多数站点把带点的写法当独立邮箱。于是同一个收件箱可以派生出 2^(len-1) 个"新邮箱"。

约束（Gmail 真实规则，生成时必须遵守，否则注册不进去）：
  * 点只能插在字符之间，不能开头/结尾，不能连续两点
  * local part 总长（含点）<= 64
  * 完整地址 <= 254
  * 6~30 字符的 local part 效果最好，太短可用变体少，太长像机器生成
"""
from __future__ import annotations

import itertools
import random


def normalize(local: str) -> str:
    """去掉所有点、转小写——用于判断"是不是同一个信箱"。"""
    return local.replace(".", "").lower()


def _apply(base: str, positions: tuple[int, ...]) -> str:
    out: list[str] = []
    ps = set(positions)
    for i, ch in enumerate(base):
        out.append(ch)
        if i in ps:
            out.append(".")
    return "".join(out)


def variant_count(local: str, min_dots: int = 1, max_dots: int | None = None) -> int:
    base = normalize(local)
    gaps = len(base) - 1
    if gaps <= 0:
        return 0
    hi = min(max_dots if max_dots is not None else gaps, gaps)
    return sum(_comb(gaps, k) for k in range(max(min_dots, 0), hi + 1))


def _comb(n: int, k: int) -> int:
    import math
    return math.comb(n, k) if 0 <= k <= n else 0


def variants(local: str, min_dots: int = 1, max_dots: int | None = None,
             limit: int | None = None, seed: int = 0) -> list[str]:
    """按"点少的优先"产出变体 local part（不含 @domain）。

    limit 为 None 时全量枚举（总量过大时自动降级为随机采样，避免爆内存）。
    """
    base = normalize(local)
    gaps = len(base) - 1
    if gaps <= 0:
        raise ValueError(f"local part 太短，无法做点号变体：{local!r}")

    hi = min(max_dots if max_dots is not None else gaps, gaps)
    lo = max(min_dots, 0)
    if lo > hi:
        lo = hi

    total = sum(_comb(gaps, k) for k in range(lo, hi + 1))
    want = total if limit is None else min(limit, total)

    out: list[str] = []
    seen: set[tuple[int, ...]] = set()

    if total <= 40000:
        # 全量枚举：按点数量升序 —— 先出 1 点、2 点，越靠前越像真人邮箱
        for k in range(lo, hi + 1):
            for combo in itertools.combinations(range(gaps), k):
                if len(out) >= want:
                    return out
                v = _apply(base, combo)
                if len(v) <= 64:
                    out.append(v)
                    seen.add(combo)
        return out

    # 组合爆炸时随机采样，保证不重复
    rng = random.Random(seed)
    counts = list(range(lo, hi + 1))
    guard = 0
    while len(out) < want and guard < want * 80:
        guard += 1
        k = rng.choice(counts)
        combo = tuple(sorted(rng.sample(range(gaps), k)))
        if combo in seen:
            continue
        v = _apply(base, combo)
        if len(v) > 64:
            continue
        seen.add(combo)
        out.append(v)
    return out


def emails(local: str, domain: str = "gmail.com", **kw) -> list[str]:
    return [f"{v}@{domain}" for v in variants(local, **kw)]


def plus_variants(local: str, count: int = 20, tags: list[str] | None = None) -> list[str]:
    """备用策略：+tag 别名。部分站点会剥离 "+"，命中率低于点号，做兜底用。"""
    base = normalize(local)
    pool = tags or [f"test{i}" for i in range(1, 200)]
    return [f"{base}+{t}" for t in pool[:count]]


if __name__ == "__main__":
    loc = "xiaochenbai"
    print(f"local={loc}  可用变体总数={variant_count(loc, 1, 6)}")
    for e in emails(loc, limit=12):
        print("  ", e)
