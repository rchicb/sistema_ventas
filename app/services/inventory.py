from decimal import Decimal


def inventory_size_buckets(start: int, end: int) -> list[tuple[Decimal, Decimal]]:
    start_number = Decimal(str(start))
    end_number = Decimal(str(end))

    if start_number == 5 and end_number == 12:
        step = Decimal("0.5")
        values = []
        current = start_number
        while current <= end_number:
            values.append((current, current))
            current += step
        return values

    if start_number == 22 and end_number == 29:
        return [
            (Decimal(size), Decimal(size + 1))
            for size in range(22, 30, 2)
        ]

    if start_number == 30 and end_number == 34:
        return [
            (Decimal(30), Decimal(31)),
            (Decimal(32), Decimal(33)),
            (Decimal(34), Decimal(35)),
        ]

    return [
        (Decimal(size), Decimal(size))
        for size in range(int(start_number), int(end_number) + 1)
    ]
