from evals.release import check_outcome, release_decision


def test_successful_responses_do_not_excuse_a_duplicate_recovery_decision():
    expected = {'http': [200, 200], 'decisions': 1}
    assert check_outcome(expected, {'http': [200, 200], 'decisions': 1}) == {}
    assert check_outcome(expected, {'http': [200, 200], 'decisions': 2}) == {
        'decisions': {'expected': 1, 'actual': 2}
    }


def test_release_requires_successful_trials_and_blocks_a_known_candidate_failure():
    passed, failed, unavailable = ({'status': state} for state in ('pass', 'fail', 'unavailable'))
    assert release_decision([passed], [passed]) == 'passed'
    assert release_decision([passed], [passed, unavailable]) == 'insufficient_evidence'
    assert release_decision([failed], [passed]) == 'insufficient_evidence'
    assert release_decision([], [passed]) == 'insufficient_evidence'
    assert release_decision([passed], [unavailable, failed]) == 'blocked'
