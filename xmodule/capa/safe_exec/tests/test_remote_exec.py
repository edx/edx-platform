"""
Tests for remote codejail execution.
"""

import json
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

from xmodule.capa.safe_exec.remote_exec import get_remote_exec, send_safe_exec_request_v0


class TestRemoteExec(TestCase):
    """Tests for remote_exec."""

    @override_settings(
        ENABLE_CODEJAIL_REST_SERVICE=True,
        CODE_JAIL_REST_SERVICE_HOST='http://localhost',
    )
    @patch('requests.post')
    def test_json_encode(self, mock_post):
        get_remote_exec({
            'code': "out = 1 + 1",
            'globals_dict': {'some_data': b'bytes', 'unusable': object()},
            'extra_files': None,
        })

        mock_post.assert_called_once()
        data_arg = mock_post.call_args_list[0][1]['data']
        payload = json.loads(data_arg['payload'])
        assert payload['globals_dict'] == {'some_data': 'bytes'}

    @override_settings(CODE_JAIL_REST_SERVICE_HOST='http://primary')
    @patch('requests.post')
    def test_host_and_timeout_overrides(self, mock_post):
        mock_post.return_value.json.return_value = {'globals_dict': {}}

        send_safe_exec_request_v0(
            {'code': '', 'globals_dict': {}, 'extra_files': None},
            host='http://second',
            read_timeout=1,
        )

        assert mock_post.call_args.args[0] == 'http://second/api/v0/code-exec'
        assert mock_post.call_args.kwargs['timeout'][1] == 1
