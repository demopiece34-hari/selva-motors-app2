"""Shared CTC decoding and conservative emitted-character confidence."""
from __future__ import annotations
from typing import Sequence


def decode_ctc_with_confidence(
    indices: Sequence[int],
    token_confidences: Sequence[float],
    alphabet: str,
    blank_index: int = 0,
) -> tuple[str, float]:
    """Collapse CTC repeats/blanks and return the minimum emitted-char confidence.

    Blank timesteps are excluded so long blank runs cannot inflate a weak plate
    transcription's confidence.
    """
    output: list[str] = []
    emitted_confidences: list[float] = []
    previous = None
    for position, raw_index in enumerate(indices):
        index = int(raw_index)
        if index != previous and index != blank_index and 1 <= index <= len(alphabet):
            output.append(alphabet[index - 1])
            if position < len(token_confidences):
                emitted_confidences.append(float(token_confidences[position]))
            else:
                emitted_confidences.append(0.0)
        previous = index
    return "".join(output), min(emitted_confidences, default=0.0)
