from array import array

from tools.verify_copy_trading_scoring import rank


def test_independent_ranking_distinguishes_clipping_and_exclusion():
    units={
        1:(array("q",[1]*10),array("d",[.2]*10),array("d",[0]*10),
           array("q"),array("d")),
        2:(array("q",[1]*10),array("d",[.1]*10),array("d",[.1]*10),
           array("q",[1]*10),array("d",[.1]*10)),
    }
    assert rank(units,2,"raw")==[2,1]
    assert rank(units,2,"clip")==[1,2]
    assert rank(units,2,"exclude")==[2]


def test_ranking_cutoff_is_strict_and_lower_window_boundary_inclusive():
    now=100*86400
    columns=(array("q",[now-90*86400]*10+[now]),array("d",[.1]*11),
             array("d",[.1]*11),array("q"),array("d"))
    assert rank({1:columns},now,"raw")==[1]
    assert rank({1:columns},now+1,"raw")==[]
