TILE_IDS = (0, 1, 2, 3)
KEEP_TILE_PLAN = object()


def validate_tile_plan(plan):
    if plan is None:
        return None
    if not isinstance(plan, dict) or plan.keys() != {"tiles", "priority_ms", "full_ms"}:
        raise ValueError("Cấu hình vùng quét góc xa không hợp lệ.")
    tiles, priority, full = plan["tiles"], plan["priority_ms"], plan["full_ms"]
    if (not isinstance(tiles, list) or not 1 <= len(tiles) <= 4
            or any(type(tile) is not int or tile not in TILE_IDS for tile in tiles)
            or len(set(tiles)) != len(tiles)):
        raise ValueError("Chọn ít nhất một ô quét ưu tiên hợp lệ.")
    if type(priority) is not int or type(full) is not int or not 250 <= full <= 2000 or not 0 <= priority < full:
        raise ValueError("Nhịp quét đủ bốn ô phải từ 250 đến 2.000 ms và dài hơn nhịp ưu tiên.")
    return {"tiles": sorted(tiles), "priority_ms": priority, "full_ms": full}


class FarTileSchedule:
    def __init__(self, plan):
        self.plan = plan
        self.shape = None
        self.next_full = self.next_priority = 0
        self.occupied_until = {}
        self.full_sweeps = self.tiles_scanned = self.frames = 0
        self.last_full = None
        self.max_full_gap_ms = 0

    def select(self, now, shape):
        if shape != self.shape or now >= self.next_full:
            if shape != self.shape:
                self.occupied_until.clear()
                self.shape = shape
            elif self.last_full is not None:
                self.max_full_gap_ms = max(self.max_full_gap_ms, (now - self.last_full) * 1000)
            self.last_full = now
            self.next_full = now + self.plan["full_ms"] / 1000
            self.next_priority = now + self.plan["priority_ms"] / 1000
            self.full_sweeps += 1
            tiles = TILE_IDS
        else:
            active = {tile for tile, expiry in self.occupied_until.items() if now < expiry}
            if now >= self.next_priority:
                active.update(self.plan["tiles"])
                self.next_priority = now + self.plan["priority_ms"] / 1000
            tiles = tuple(sorted(active))
        self.tiles_scanned += len(tiles)
        self.frames += 1
        return tiles

    def observe(self, now, occupied):
        for tile in occupied:
            self.occupied_until[tile] = now + self.plan["full_ms"] / 1000

    def snapshot(self):
        return {"plan": self.plan, "full_sweeps": self.full_sweeps,
                "max_full_gap_ms": round(self.max_full_gap_ms),
                "tiles_per_frame": round(self.tiles_scanned / self.frames, 2) if self.frames else 0}
