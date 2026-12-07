"""M3 dense tissue healing profile & tensile retention vector recall subpackage."""

from surgical_suture_recall.tissue_vector_recall.contracts import (
    TISSUE_FEATURE_NAMES,
    DenseRecallHit,
    DenseRecallResult,
    TissueProfileVector,
    TissueVectorConfig,
)
from surgical_suture_recall.tissue_vector_recall.service import TissueVectorService

__all__ = [
    "TISSUE_FEATURE_NAMES",
    "DenseRecallHit",
    "DenseRecallResult",
    "TissueProfileVector",
    "TissueVectorConfig",
    "TissueVectorService",
]
