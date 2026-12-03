import math
from dataclasses import dataclass, field

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score

from .features import FEATURES, WeaveFeatures

SPLITS = ("训练", "校准", "留出", "待处理")


@dataclass
class ModelBundle:
    train: list
    calibrate: list
    holdout: list
    pending: list
    encoder: WeaveFeatures
    baseline_model: LogisticRegression
    crossed_model: LogisticRegression
    calibrator: LogisticRegression
    scores: dict = field(default_factory=dict)

    def crossed_logit(self, rows):
        return self.crossed_model.decision_function(self.encoder.transform(rows, True)).reshape(-1, 1)

    def crossed_probability(self, rows):
        return np.asarray(
            self.calibrator.predict_proba(self.crossed_logit(rows))[:, 1], dtype=float
        )


def split_rows(rows):
    grouped = {split: [row for row in rows if row["split"] == split] for split in SPLITS}
    return grouped["训练"], grouped["校准"], grouped["留出"], grouped["待处理"]


def _check_batches(train, calibrate, holdout, pending):
    for data, name in ((train, "训练"), (calibrate, "校准"), (holdout, "留出")):
        labels = [row["fault"] for row in data]
        if len(data) < 20 or any(value not in (0, 1) for value in labels) or min(labels.count(0), labels.count(1)) < 5:
            raise ValueError("训练、校准和留出批各需至少 20 条有真值的记录，两类各至少 5 条。")
        for row in data:
            for key in FEATURES:
                value = row.get(key)
                if value is None or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError(
                        f"{name}批样片 {row.get('sample_id')} 的「{key}」读数必须齐全；"
                        "量具断讯缺读只允许出现在待处理样片。"
                    )
    if not pending or any(row["fault"] is not None for row in pending):
        raise ValueError("需要至少一条无真值的待复穿样。")


def fit_bundle(rows):
    train, calibrate, holdout, pending = split_rows(rows)
    _check_batches(train, calibrate, holdout, pending)
    encoder = WeaveFeatures(train)
    y_train = [int(row["fault"]) for row in train]
    y_cal = [int(row["fault"]) for row in calibrate]
    y_hold = [int(row["fault"]) for row in holdout]
    scores = {}
    baseline_model = None
    crossed_model = None
    calibrator = None
    for crossed, name in ((False, "主项基线"), (True, "含交叉")):
        model = LogisticRegression(C=2, max_iter=300).fit(
            encoder.transform(train, crossed), y_train
        )

        def logit(data, model=model, crossed=crossed):
            return model.decision_function(encoder.transform(data, crossed)).reshape(-1, 1)

        batch_calibrator = LogisticRegression(C=5).fit(logit(calibrate), y_cal)
        hold_prob = batch_calibrator.predict_proba(logit(holdout))[:, 1]
        scores.update(
            {
                f"{name}留出 Brier": brier_score_loss(y_hold, hold_prob),
                f"{name}留出 AUC": roc_auc_score(y_hold, hold_prob),
            }
        )
        if crossed:
            crossed_model = model
            calibrator = batch_calibrator
        else:
            baseline_model = model
    return ModelBundle(
        train=train,
        calibrate=calibrate,
        holdout=holdout,
        pending=pending,
        encoder=encoder,
        baseline_model=baseline_model,
        crossed_model=crossed_model,
        calibrator=calibrator,
        scores=scores,
    )


def train(rows):
    bundle = fit_bundle(rows)
    forecasts = bundle.crossed_probability(bundle.pending)
    return bundle.pending, forecasts, bundle.scores
