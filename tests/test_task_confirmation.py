"""Synthetic native card shapes; no account values, URL tokens or live reads."""

from copy import deepcopy
import json

import pytest

from src.infrastructure.task_confirmation import parse_confirmation_replies


def _button(label='Allow', prompt='synthetic-allow'):
    return [label, [None, None, None, prompt]]


def _remote_card():
    allow, deny = _button(), _button('Do not allow', 'synthetic-deny')
    details = [[None, None, 'Public read-only fixture context']]
    override = ['Browser permission', 'Synthetic public browsing only', None, None, details,
                None, [allow], [deny]]
    return [None, 'Browser permission', 'Synthetic public browsing only', None, None, None,
            None, [allow], [deny], 1, None, details, None,
            [['vm', 'Remote browser', 'Works away from the device', override, None, 'cloud']]]


def _parse(card, *, rid='r_fixture'):
    return parse_confirmation_replies(card, chat_id='c_fixture', response_id=rid, candidate_id='rc_fixture')


def test_real_remote_permission_shape_includes_field8_allow_and_opaque_choice_bound_options():
    card = _remote_card()
    before = deepcopy(card)
    parsed = _parse(card)
    assert parsed['input_card']['requires_option_id'] is True
    assert [(option['label'], option['prompt'], option['choice_label']) for option in parsed['input_options']] == [
        ('Allow', 'synthetic-allow', 'Remote browser'), ('Do not allow', 'synthetic-deny', 'Remote browser'),
    ]
    assert all(reply['action_choice_id'] == 'vm' for reply in parsed['input_card']['replies'])
    assert [reply['action_path'] for reply in parsed['input_card']['replies']] == [[7, 0], [8, 0]]
    assert card == before
    assert 'action_choice_id' not in json.dumps(parsed['input_options'])


def test_same_button_query_in_different_native_choices_has_distinct_ids_and_exact_override():
    card = _remote_card()
    second = deepcopy(card[13][0])
    second[0:2] = ['local_chrome:synthetic-device', 'Local browser']
    second[3][6] = [_button('Allow local', 'synthetic-allow')]
    card[13].append(second)
    parsed = _parse(card)
    assert len(parsed['input_options']) == 4
    assert len({option['input_option_id'] for option in parsed['input_options']}) == 4
    assert parsed['input_options'][2]['label'] == 'Allow local'
    assert parsed['input_card']['replies'][2]['action_choice_id'] == 'local_chrome:synthetic-device'


@pytest.mark.parametrize('change', ['turn', 'body', 'choice_id', 'button', 'extra_metadata'])
def test_option_ids_bind_the_exact_turn_and_entire_card_not_only_its_button_text(change):
    card = _remote_card()
    first = _parse(card)['input_options'][0]['input_option_id']
    rid = 'r_changed' if change == 'turn' else 'r_fixture'
    if change == 'body':
        card[2] = 'Changed requested effect'
    elif change == 'choice_id':
        card[13][0][0] = 'different-returned-native-choice'
    elif change == 'button':
        card[13][0][3][6][0][1][3] = 'changed-exact-query'
    elif change == 'extra_metadata':
        card[11][0][2] = 'Changed native context'
    assert _parse(card, rid=rid)['input_options'][0]['input_option_id'] != first


@pytest.mark.parametrize('change', ['subagent', 'selected', 'agent_auth', 'duplicate_choices', 'invalid_choices',
                                    'unknown_choice_field', 'unknown_override_field', 'action_output', 'hidden_control',
                                    'unknown_button_control', 'ambiguous_oneof', 'malformed_group', 'unknown_card_context'])
def test_unsupported_or_unverified_native_card_shapes_expose_no_executable_reply(change):
    card = _remote_card()
    if change in ('subagent', 'selected', 'agent_auth'):
        card.extend([None] * (20 - len(card)))
        card[{'subagent': 18, 'selected': 14, 'agent_auth': 19}[change]] = 'synthetic-native-context'
    elif change == 'duplicate_choices':
        card[13].append(deepcopy(card[13][0]))
    elif change == 'invalid_choices':
        card[13] = {'not': 'a-native-array'}
    elif change == 'unknown_choice_field':
        card[13][0].append('unknown-field')
    elif change == 'unknown_override_field':
        card[13][0][3].append('unknown-field')
    elif change == 'action_output':
        card[13][0][3][6][0][1] = [None, None, ['unknown-output-oneof']]
    elif change in ('hidden_control', 'unknown_button_control'):
        card[13][0][3][6][0].extend([False, True if change == 'hidden_control' else ['unknown-control']])
    elif change == 'ambiguous_oneof':
        card[13][0][3][6][0][1][1] = 'https://example.invalid/'
    elif change == 'unknown_card_context':
        card.extend([None] * (20 - len(card)))
        card.append(['unknown-context'])
    else:
        card[13][0][3][6] = 'not-a-button-list'
    parsed = _parse(card)
    assert not parsed['input_options'] and not parsed['input_card']['replies']
    assert parsed['input_card']['unsupported'] is True


def test_disabled_native_button_is_not_an_executable_option_and_empty_override_uses_parent_group():
    card = _remote_card()
    card[13][0][3][6] = []
    card[7][0].append(True)
    parsed = _parse(card)
    assert [option['label'] for option in parsed['input_options']] == ['Do not allow']
    assert parsed['input_card']['replies'][0]['action_choice_id'] == 'vm'


def test_button_slot9_post_click_label_is_accepted_and_prefers_always_allow():
    from src.infrastructure.task_confirmation import (
        native_clarification_card,
        native_confirmation_card,
        select_auto_approve_option,
    )

    def _btn9(label, clicked):
        return [label, [None, None, None, label], None, None, None, None, None, None, None, clicked]

    card = [
        None,
        'GitHub MCP Server',
        'Let Gemini use **Push files to repository**?',
        None,
        None,
        None,
        [_btn9('Always allow', 'Always allowed')],
        [_btn9('Allow once', 'Allowed once')],
        [_btn9("Don't allow", 'Declined')],
        2,
        'Choose permissions',
    ]
    parsed = _parse(card)
    assert parsed['input_card'].get('unsupported') is not True
    assert [o['label'] for o in parsed['input_options']] == ['Always allow', 'Allow once', "Don't allow"]
    assert select_auto_approve_option(parsed) == {
        'input_option_id': parsed['input_options'][0]['input_option_id'],
        'prompt': 'Always allow',
    }

    # Invalid non-string at slot 9 must still fail closed.
    bad_card = deepcopy(card)
    bad_card[6][0][9] = 123
    bad_parsed = _parse(bad_card)
    assert bad_parsed['input_card']['unsupported'] is True

    # Multi-card candidate[12][34]: skip leading info card, pick card with confirmation buttons.
    details = [None] * 35
    details[34] = [
        [['http://googleusercontent.com/action_card_content/info'], {'154': [None, 'InfoCard', 'Only info']}],
        [['http://googleusercontent.com/action_card_content/confirm'], {'154': card}],
    ]
    cand = [None] * 13
    cand[0], cand[8], cand[12] = 'rc_multi', [2], details
    assert native_confirmation_card(cand) == card

    # Field 151 multi-question clarification card must be detected separately and never auto-answered.
    clarify_details = [None] * 35
    clarify_details[34] = [[{'151': [[['Which scope?', [['Option A', 'Option A'], ['Option B', 'Option B']], 1]]]}]]
    clarify_cand = [None] * 13
    clarify_cand[0], clarify_cand[8], clarify_cand[12] = 'rc_clarify', [2], clarify_details
    assert native_confirmation_card(clarify_cand) is None
    assert native_clarification_card(clarify_cand) is not None


def test_historical_card_shapes_traditional_chinese_two_button_browser_and_rond100_suppress():
    from src.infrastructure.task_confirmation import (
        native_confirmation_card,
        one_time_browser_option,
        select_auto_approve_option,
    )

    # 1. Traditional Chinese suggestion edit card (確定 / 略過)
    tc_card = [
        None,
        '對共用文件提出的建議編輯（變更歸屬於您）',
        'agent.md',
        None,
        None,
        None,
        [_button('確定', '確定')],
        None,
        [_button('略過', '略過')],
        1,
    ]
    tc_parsed = _parse(tc_card)
    assert select_auto_approve_option(tc_parsed) == {
        'input_option_id': tc_parsed['input_options'][0]['input_option_id'],
        'prompt': '確定',
    }

    # 2. Two-button browser card without choice selector (slots 6 and 8)
    browser_two_btn = [
        None,
        '浏览器',
        '要允许 Gemini 共享信息来完成任务吗？',
        None,
        None,
        None,
        [_button('允许', '允许')],
        None,
        [_button('不允许', '不允许')],
        1,
    ]
    browser_parsed = _parse(browser_two_btn)
    expected_allow = {
        'input_option_id': browser_parsed['input_options'][0]['input_option_id'],
        'prompt': '允许',
    }
    assert one_time_browser_option(browser_parsed) == expected_allow
    assert select_auto_approve_option(browser_parsed) == expected_allow

    # 3. shield_lock_rond100 warning with slot 16 suppression text is accepted; non-rond100 still fails closed
    rond_card = [
        None,
        '无法备份已关联的文件夹。要继续执行吗？',
        'Cannot backup folder',
        None,
        None,
        None,
        [_button('继续', '继续')],
        None,
        [_button('停止', '停止')],
        1,
        None,
        None,
        None,
        None,
        None,
        'shield_lock_rond100',
        '不再显示。当无法备份文件时，Gemini 将不会在继续任务前请求批准。',
    ]
    rond_parsed = _parse(rond_card)
    assert rond_parsed['input_card'].get('unsupported') is not True
    assert select_auto_approve_option(rond_parsed) == {
        'input_option_id': rond_parsed['input_options'][0]['input_option_id'],
        'prompt': '继续',
    }
    non_rond_with_slot16 = deepcopy(rond_card)
    non_rond_with_slot16[15] = 'other_badge'
    assert _parse(non_rond_with_slot16)['input_card']['unsupported'] is True

    # 4. Multi-card candidate[12][34]: prefer parent card over subagent mirror card carrying key '8'
    sub_card = [None, 'Subagent Card', 'Sub body', None, None, None, [_button('允许', '允许')], None, [_button('不允许', '不允许')]]
    parent_card = [None, 'Parent Card', 'Parent body', None, None, None, [_button('允许', '允许')], None, [_button('不允许', '不允许')]]
    details = [None] * 35
    details[34] = [
        [[''], {'8': ['c_1122334455667788', 'r_sub', 'rc_sub', False], '154': sub_card}],
        [[''], {'154': parent_card}],
    ]
    cand = [None] * 13
    cand[0], cand[8], cand[12] = 'rc_parent', [2], details
    assert native_confirmation_card(cand) == parent_card
