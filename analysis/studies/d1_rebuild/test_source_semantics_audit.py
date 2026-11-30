from array import array

from analysis.studies.d1_rebuild.source_semantics_audit import selected,sorted_series


def test_sorting_uses_timestamp_then_loss_for_multiset_comparison():
    times,losses=sorted_series(array("q",[2,1,1]),array("d",[3,5,4]))
    assert list(times)==[1,1,2]
    assert list(losses)==[4,5,3]


def test_score_window_excludes_ranking_time_and_includes_lower_boundary():
    now=100*86400
    columns=[array("q",[now-90*86400]*10+[now]),
             array("d",[0.1]*10+[100]),
             array("d",[0.1]*10+[100]),
             array("q",[now-90*86400]*10+[now]),
             array("d",[0.1]*10+[100])]
    assert selected({"wallet":columns},now,"raw")==["wallet"]
    assert selected({"wallet":columns},now+1,"raw")==[]


def test_excluding_invalid_rows_changes_minimum_count_eligibility():
    columns=[array("q",[1]*10),array("d",[0.2]*10),array("d",[0.1]*10),
             array("q",[1]*9),array("d",[0.1]*9)]
    assert selected({"wallet":columns},2,"raw")==["wallet"]
    assert selected({"wallet":columns},2,"clip")==["wallet"]
    assert selected({"wallet":columns},2,"exclude")==[]
