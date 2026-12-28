"""Self-contained synthetic clinical fixtures and adversarial verification harness."""

from medveil.testing.adversarial import AdversarialResult, run_adversarial_suite
from medveil.testing.fixtures import (
    HEADERS,
    generate_demo_dataset,
    make_condition_row,
    make_medication_row,
    make_observation_row,
    make_patient_row,
    write_clinical_folder,
)

__all__ = [
    "AdversarialResult",
    "HEADERS",
    "generate_demo_dataset",
    "make_condition_row",
    "make_medication_row",
    "make_observation_row",
    "make_patient_row",
    "run_adversarial_suite",
    "write_clinical_folder",
]
