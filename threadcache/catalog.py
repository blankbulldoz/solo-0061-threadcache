from dataclasses import dataclass

from .faults import Problem
from .weights import Weights, build_weights, identity


@dataclass(frozen=True)
class Model:
    name: str
    label: str
    context: int
    width: int
    signature: str
    weights: Weights

    def public(self):
        return {key: getattr(self, key) for key in ('name', 'label', 'context', 'width', 'signature')}


def _model(name, label, seed, width, context):
    weights = build_weights(seed, width, context)
    return Model(name, label, context, width, identity(weights), weights)


MODELS = {
    model.name: model for model in (
        _model('spruce', '云杉 · 6 维', 93477, 6, 48),
        _model('cedar', '黄杉 · 4 维', 81723, 4, 48),
    )
}


def get_model(name):
    if not isinstance(name, str) or name not in MODELS:
        raise Problem('model', '未知模型，请选择权重目录中的模型')
    return MODELS[name]
