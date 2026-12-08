import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from tools import relay_preflight as probe

ENV={"SUBOT_CLOUDFLARE_URL":"https://worker.account.workers.dev/v1/relay",
     "SUBOT_CLOUDFLARE_TOKEN":"a"*32,"SUBOT_CLOUDFLARE_ENABLED":"0"}


def response(status,code):
    result=Mock(status=status)
    result.getheader.side_effect=lambda name: {"Content-Type":"application/json",
                                                "Cache-Control":"no-store"}.get(name)
    result.read.return_value=('{"error":"'+code+'"}').encode()
    return result


class RelayPreflightTests(unittest.TestCase):
    def test_disabled_application_remains_disabled(self):
        settings=probe.load_settings(ENV)
        self.assertTrue(settings.usable())
        self.assertEqual(ENV["SUBOT_CLOUDFLARE_ENABLED"],"0")
        self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"],repr(settings))

    @patch("tools.relay_preflight.http.client.HTTPSConnection")
    def test_only_invalid_operations_and_exact_origin(self, connection):
        conn=connection.return_value
        conn.getresponse.side_effect=[response(404,"route"),response(405,"method"),
                                      response(401,"auth"),response(400,"operation")]
        self.assertTrue(all(probe.checks(probe.load_settings(ENV)).values()))
        self.assertEqual(connection.call_count,4)
        self.assertTrue(all(call.args[0]=="worker.account.workers.dev"
                            for call in connection.call_args_list))
        calls=conn.request.call_args_list
        self.assertEqual([call.args for call in calls],
                         [("POST","/v1/relay?probe=1"),("GET","/v1/relay"),
                          ("POST","/v1/relay"),("POST","/v1/relay")])
        self.assertTrue(all("Authorization" not in call.kwargs["headers"] for call in calls[:3]))
        self.assertEqual(calls[3].kwargs["headers"]["Authorization"],"Bearer "+ENV["SUBOT_CLOUDFLARE_TOKEN"])
        self.assertEqual(calls[3].kwargs["body"],b"{}")
        self.assertEqual(conn.close.call_count,4)

    @patch("tools.relay_preflight.http.client.HTTPSConnection")
    def test_invalid_configuration_never_connects(self,connection):
        self.assertEqual(probe.checks(probe.load_settings({})),{"configuration":False})
        connection.assert_not_called()

    @patch("tools.relay_preflight.http.client.HTTPSConnection")
    def test_wrong_error_body_or_status_is_not_acceptance(self,connection):
        conn=connection.return_value
        settings=probe.load_settings(ENV)
        conn.getresponse.side_effect=[response(401,"other"),response(302,"auth"),
                                      response(401,"auth")]
        # Correct HTTP status but wrong worker identity/response is not enough.
        self.assertFalse(probe.rejected(settings,"POST","/v1/relay",401,"auth"))
        self.assertFalse(probe.rejected(settings,"POST","/v1/relay",401,"auth"))
        self.assertTrue(probe.rejected(settings,"POST","/v1/relay",401,"auth"))

    @patch("tools.relay_preflight.http.client.HTTPSConnection")
    def test_bad_public_probe_never_sends_token(self,connection):
        conn=connection.return_value
        conn.getresponse.side_effect=[response(404,"wrong"),response(405,"method"),
                                      response(401,"auth")]
        results=probe.checks(probe.load_settings(ENV))
        self.assertFalse(results["authenticated_invalid_operation_rejected"])
        self.assertEqual(conn.request.call_count,3)
        self.assertTrue(all("Authorization" not in call.kwargs["headers"]
                            for call in conn.request.call_args_list))

    def test_managed_and_fingerprint(self):
        from runtime_safety import FINGERPRINT_FILES
        from tools.publish_space import MANAGED, PRIVATE
        self.assertEqual(MANAGED.count("tools/relay_preflight.py"),1)
        self.assertEqual(FINGERPRINT_FILES.count("tools/relay_preflight.py"),1)
        self.assertFalse(set(MANAGED)&set(PRIVATE))

    @patch("tools.relay_preflight.podnapisi_search")
    @patch("tools.relay_preflight.checks",return_value={"configuration":True,"auth":True})
    @patch("tools.relay_preflight.load_settings")
    def test_no_upstream_by_default_and_explicit_opt_in(self,load,checks,upstream):
        load.return_value=probe.load_settings.return_value
        output=io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(probe.main([]),0)
        upstream.assert_not_called()
        self.assertIn("upstream_metadata: NOT_TESTED",output.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(probe.main(["--upstream","--title","Fixture","--year","2000"]),0)
        upstream.assert_called_once()
        self.assertEqual(upstream.call_args.args[1]["keywords"],"Fixture")

    @patch("tools.relay_preflight.podnapisi_search")
    @patch("tools.relay_preflight.checks",return_value={"configuration":True,"auth":False})
    @patch("tools.relay_preflight.load_settings")
    def test_failed_auth_blocks_upstream(self,load,checks,upstream):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(probe.main(["--upstream","--title","Fixture","--year","2000"]),1)
        upstream.assert_not_called()


if __name__=="__main__":
    unittest.main()


class RelayTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_handler_checks_without_disclosing_values(self):
        import ast
        import asyncio
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        tree=ast.parse((Path(__file__).resolve().parents[1]/"handlers.py").read_text())
        method=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef)
                    and n.name=="test_relay_command")
        async def run(func):
            return func()
        env=dict(Update=object,ContextTypes=SimpleNamespace(DEFAULT_TYPE=object),
                 callback_owner=lambda update: (1,2),relay_check_lock=asyncio.Lock(),
                 _run_service=run)
        exec(compile(ast.Module(body=[method],type_ignores=[]),"<relay-handler>","exec"),env)
        message=SimpleNamespace(reply_text=AsyncMock())
        with patch.object(probe,"load_settings",return_value=probe.load_settings(ENV)), \
             patch.object(probe,"checks",return_value={"configuration":True,
                 "authenticated_invalid_operation_rejected":True}) as checks:
            await env[method.name](SimpleNamespace(message=message),None)
        checks.assert_called_once()
        text=message.reply_text.await_args.args[0]
        self.assertIn("المصادقة بالمفتاح المشترك: ناجح",text)
        self.assertNotIn(ENV["SUBOT_CLOUDFLARE_TOKEN"],text)
        self.assertNotIn(ENV["SUBOT_CLOUDFLARE_URL"],text)
        message.reply_text.reset_mock()
        env["callback_owner"]=lambda update: None
        await env[method.name](SimpleNamespace(message=message),None)
        message.reply_text.assert_not_called()
