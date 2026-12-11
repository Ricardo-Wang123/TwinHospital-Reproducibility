"""PriMock57 timing tool, on fictional TextGrid transcripts."""

import pytest

from twinhospital.tools import primock57_timing as timing


def textgrid(intervals):
    body = "".join(
        f"        intervals [{i}]:\n            xmin = {start} \n            xmax = {end} \n"
        f'            text = "{text}" \n'
        for i, (start, end, text) in enumerate(intervals, 1)
    )
    return (
        'File type = "ooTextFile"\nObject class = "TextGrid"\n\nxmin = 0 \nxmax = 100 \n'
        'tiers? <exists> \nsize = 1 \nitem []: \n    item [1]:\n        class = "IntervalTier" \n'
        f"        intervals: size = {len(intervals)} \n{body}"
    )


def write(folder, name, doctor, patient):
    (folder / f"{name}_doctor.TextGrid").write_text(textgrid(doctor), encoding="utf-8")
    (folder / f"{name}_patient.TextGrid").write_text(textgrid(patient), encoding="utf-8")


def words(n):
    return " ".join(["word"] * n)


def test_fillers_and_tags_are_not_content_words():
    assert timing.count_words("Um, I have <UNSURE>chest pain</UNSURE> uh-huh <UNIN/>") == (6, 4)


def test_corpus_merges_turns_and_keeps_unintelligible_speech_out_of_rates(tmp_path):
    write(
        tmp_path,
        "c1",
        doctor=[(0, 0.5, ""), (0.5, 2.5, words(4)), (2.5, 4.5, "um " + words(4))],
        patient=[(4.5, 6.5, words(4)), (6.5, 8.5, "<UNIN/> " + words(2))],
    )
    (record,) = timing.read_corpus(tmp_path)
    assert record["seconds"] == pytest.approx(8.0)
    assert record["turns"] == 2
    assert record["content_words"] == 14
    assert record["doctor"]["turn_content_words"] == [8]
    assert record["patient"]["clear_content_words"] == 4
    assert record["patient"]["clear_seconds"] == pytest.approx(2.0)
    summary = timing.rates([record])
    assert summary["doctor"]["pooled_content_wpm"] == pytest.approx(120.0)
    assert summary["doctor"]["filler_share"] == pytest.approx(1 / 9, abs=1e-3)
    assert summary["patient"]["pooled_content_wpm"] == pytest.approx(120.0)


def test_leave_one_out_is_exact_when_every_consultation_has_one_rate(tmp_path):
    write(tmp_path, "c1", doctor=[(0, 4, words(8))], patient=[(4, 6, words(4))])
    write(tmp_path, "c2", doctor=[(0, 8, words(16))], patient=[(8, 10, words(4))])
    write(tmp_path, "c3", doctor=[(0, 2, words(4))], patient=[(2, 6, words(8))])
    write(tmp_path, "c4", doctor=[(0, 6, words(12))], patient=[(6, 7, words(2)), (7.5, 8, words(2))])
    records = timing.read_corpus(tmp_path)
    results = timing.leave_one_out(records)
    assert set(results) == {*timing.MODELS, "default_timing_uncalibrated"}
    exact = results["dialogue_rate"]
    assert exact["absolute_percentage_error"]["max"] == pytest.approx(0.0, abs=1e-9)
    assert exact["coefficients_full_fit"] == [pytest.approx(0.5)]
    assert exact["pairs"] == 5  # c1 and c3 last equally long, so that pair is left out
    assert exact["pairs_ordered_correctly"] == 1.0
    default = results["default_timing_uncalibrated"]
    assert default["coefficients_full_fit"] == [timing.DEFAULT_SECONDS_PER_PATIENT_TURN]
    assert default["mean_signed_percentage_error"] > 0


def test_two_predictor_least_squares_recovers_coefficients():
    xs = [[10, 1], [20, 3], [5, 4], [40, 2]]
    ys = [0.25 * a + 1.5 * b for a, b in xs]
    assert timing._least_squares(xs, ys) == [pytest.approx(0.25), pytest.approx(1.5)]


def test_missing_transcripts_are_an_error(tmp_path):
    with pytest.raises(ValueError):
        timing.read_corpus(tmp_path)
