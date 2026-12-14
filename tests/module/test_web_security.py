"""Tests for web login and network exposure"""

import unittest
from unittest import mock

from flask import Flask
from flask.sessions import SecureCookieSessionInterface

from module import web
from module.app import Application


def _app(host, secret="", debug=False):
    return mock.Mock(
        web_host=host, web_port=5000, web_login_secret=secret, debug_web=debug
    )


class WebSecurityTestCase(unittest.TestCase):
    def setUp(self):
        flask_app = web.get_flask_app()
        for patcher in (
            mock.patch.dict(flask_app.config),
            mock.patch.object(web, "web_login_users", {}),
            mock.patch.object(web, "_web_app", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _bound_host(self, app):
        """Run init_web without starting a server and return the host it binds."""
        with mock.patch.object(web.threading, "Thread") as thread, mock.patch.object(
            web.get_flask_app(), "run"
        ) as run:
            web.init_web(app)
            kwargs = thread.call_args.kwargs
            kwargs["target"](*kwargs.get("args", ()))
            return run.call_args.args[0]

    def test_cookie_signed_with_old_fixed_key_is_rejected(self):
        web.web_login_users = {"root": "password"}
        attacker = Flask("attacker")
        attacker.secret_key = "tdl"
        serializer = SecureCookieSessionInterface().get_signing_serializer(attacker)
        client = web.get_flask_app().test_client()
        client.set_cookie(
            "session", serializer.dumps({"_user_id": "root", "_fresh": True})
        )
        self.assertEqual(client.get("/get_download_list").status_code, 302)

    def test_password_login_still_works(self):
        web.web_login_users = {"root": "password"}
        client = web.get_flask_app().test_client()
        wrong = web.deAesCrypt.encrypt("wrong").decode()
        right = web.deAesCrypt.encrypt("password").decode()
        self.assertEqual(
            client.post("/login", data={"password": wrong}).get_json(), {"code": "0"}
        )
        self.assertEqual(client.get("/get_download_list").status_code, 302)
        self.assertEqual(
            client.post("/login", data={"password": right}).get_json(), {"code": "1"}
        )
        self.assertEqual(client.get("/get_download_list").status_code, 200)

    def test_without_password_only_listens_locally(self):
        for debug in (False, True):
            for host in ("0.0.0.0", "::", "192.168.1.5", "example.com", "", None):
                with self.subTest(host=host, debug=debug):
                    self.assertEqual(
                        self._bound_host(_app(host, debug=debug)), "127.0.0.1"
                    )

    def test_allowed_hosts_are_kept(self):
        for host, secret in (
            ("127.0.0.1", ""),
            ("localhost", ""),
            ("::1", ""),
            ("0.0.0.0", "password"),
            ("192.168.1.5", "password"),
        ):
            with self.subTest(host=host):
                self.assertEqual(self._bound_host(_app(host, secret)), host)

    def test_config_defaults(self):
        app = Application("", "")
        self.assertEqual(app.web_host, "127.0.0.1")
        # A blank `web_login_secret:` is None in YAML; it must not become "None"
        app.assign_config(
            {
                "api_id": 1,
                "api_hash": "x",
                "media_types": [],
                "file_formats": {},
                "web_login_secret": None,
            }
        )
        self.assertEqual(app.web_login_secret, "")

    def test_docker_listens_on_all_container_addresses(self):
        with mock.patch.dict("os.environ", {"TMD_WEB_HOST": "0.0.0.0"}):
            self.assertEqual(self._bound_host(_app("127.0.0.1")), "0.0.0.0")
            self.assertEqual(
                web.get_web_url(_app("127.0.0.1")), "http://127.0.0.1:5000/"
            )

    def test_browser_opens_once_the_server_answers(self):
        app = _app("127.0.0.1")
        app.open_browser = True
        with mock.patch.object(web.webbrowser, "open") as browser, mock.patch.object(
            web.socket, "create_connection", side_effect=[OSError(), mock.Mock()]
        ), mock.patch.object(web.threading, "Thread") as thread, mock.patch.dict(
            "os.environ", {"DISPLAY": ":0"}
        ):
            web.open_browser(app)
            thread.call_args.kwargs["target"]()
            browser.assert_called_once_with("http://127.0.0.1:5000/")

            thread.reset_mock()
            app.open_browser = False
            web.open_browser(app)
            app.open_browser = True
            with mock.patch.dict("os.environ", {"TMD_OPEN_BROWSER": "0"}):
                web.open_browser(app)
            thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
