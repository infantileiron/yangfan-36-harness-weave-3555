import numpy as np

FEATURES = ("tension", "opening", "repeat")


class WeaveFeatures:
    def __init__(self, train):
        raw = self.raw(train)
        if raw.size == 0 or not np.isfinite(raw).all():
            raise ValueError("训练批在张力、开口和纹样周期上都需有完整读数。")
        self.center = raw.mean(axis=0)
        self.scale = raw.std(axis=0)
        if (self.scale < 1e-6).any():
            raise ValueError("训练批在张力、开口和纹样周期上都需有非零变化。")

    @staticmethod
    def raw(rows):
        # 量具断讯产生的空读数以 None 表示，这里转为 NaN，由 transform 按训练均值中心化补位。
        return np.array(
            [[np.nan if row[key] is None else row[key] for key in FEATURES] for row in rows],
            dtype=float,
        )

    def transform(self, rows, crossed):
        values = (self.raw(rows) - self.center) / self.scale
        # 缺读按训练均值补位：标准化后为 0；交叉项在标准化空间相乘，缺项对应的交叉贡献同步遮断。
        values = np.nan_to_num(values, nan=0.0)
        if not crossed:
            return values
        tension, opening, repeat = values.T
        return np.column_stack((values, tension * opening, opening * repeat))
