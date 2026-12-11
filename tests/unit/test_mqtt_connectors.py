"""Tests for MQTT source and sink connectors."""
from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.mqtt.sink import MqttSink
from tram.connectors.mqtt.source import MqttSource
from tram.core.exceptions import SinkError, SourceError


class TestMqttSource:
    def test_import_error_raises_source_error(self):
        with patch.dict(sys.modules, {"paho": None, "paho.mqtt": None, "paho.mqtt.client": None}):
            source = MqttSource({"host": "localhost", "topic": "test"})
            with pytest.raises(SourceError, match="paho-mqtt"):
                list(source.read())

    def test_read_yields_messages(self):
        mock_client = MagicMock()
        source = MqttSource({"host": "localhost", "topic": "test/#", "port": 1883})
        # Pre-populate queue and set stop event so the generator drains and exits
        source._queue.put((b'{"x":1}', {"mqtt_topic": "test/a", "mqtt_qos": 0}))
        source._stop_event.set()

        with patch.object(source, "_get_mqtt_client", return_value=mock_client):
            results = list(source.read())

        assert len(results) >= 1
        assert results[0][0] == b'{"x":1}'

    def test_tls_set_called_when_tls_true(self):
        mock_mqtt_client = MagicMock()
        mock_paho_mqtt = MagicMock()
        mock_paho_mqtt.client.Client.return_value = mock_mqtt_client
        with patch.dict(sys.modules, {"paho": MagicMock(), "paho.mqtt": mock_paho_mqtt}):
            source = MqttSource({"host": "localhost", "topic": "test", "tls": True})
            source._get_mqtt_client()
        mock_mqtt_client.tls_set.assert_called_once()

    def test_username_pw_set_called(self):
        mock_mqtt_client = MagicMock()
        mock_paho_mqtt = MagicMock()
        mock_paho_mqtt.client.Client.return_value = mock_mqtt_client
        with patch.dict(sys.modules, {"paho": MagicMock(), "paho.mqtt": mock_paho_mqtt}):
            source = MqttSource({"host": "localhost", "topic": "test", "username": "user", "password": "pass"})
            source._get_mqtt_client()
        mock_mqtt_client.username_pw_set.assert_called_once_with("user", "pass")


class TestMqttSink:
    def test_import_error_raises_sink_error(self):
        with patch.dict(sys.modules, {
            "paho": None, "paho.mqtt": None,
            "paho.mqtt.client": None, "paho.mqtt.publish": None,
        }):
            sink = MqttSink({"host": "localhost", "topic": "test"})
            with pytest.raises(SinkError, match="paho-mqtt"):
                sink.write(b"data", {})

    def test_publish_called(self):
        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_client.publish.return_value = mock_result

        with patch.object(MqttSink, "_get_mqtt_client", return_value=mock_client):
            sink = MqttSink({"host": "localhost", "topic": "test/out"})
            sink.write(b'{"x":1}', {})

        mock_client.publish.assert_called_once_with(
            "test/out", payload=b'{"x":1}', qos=0, retain=False
        )

    def test_retain_flag(self):
        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_client.publish.return_value = mock_result

        with patch.object(MqttSink, "_get_mqtt_client", return_value=mock_client):
            sink = MqttSink({"host": "localhost", "topic": "test", "retain": True})
            sink.write(b"data", {})

        _, kwargs = mock_client.publish.call_args
        assert kwargs["retain"] is True

    def test_tls_set_for_sink(self):
        mock_mqtt_client = MagicMock()
        mock_result = MagicMock()
        mock_mqtt_client.publish.return_value = mock_result
        mock_paho_mqtt = MagicMock()
        mock_paho_mqtt.client.Client.return_value = mock_mqtt_client
        with patch.dict(sys.modules, {"paho": MagicMock(), "paho.mqtt": mock_paho_mqtt}):
            sink = MqttSink({"host": "localhost", "topic": "test", "tls": True})
            sink._get_mqtt_client()
        mock_mqtt_client.tls_set.assert_called_once()


class TestMqttHardening:
    def test_callback_api_version2_passed_and_callbacks_handle_v2_signatures(self, caplog):
        import logging
        import types

        fake_client = MagicMock()
        captured_kwargs: dict = {}

        class FakeCallbackAPIVersion:
            VERSION2 = "v2-sentinel"

        def fake_client_ctor(**kwargs):
            captured_kwargs.update(kwargs)
            return fake_client

        fake_client_mod = types.SimpleNamespace(
            CallbackAPIVersion=FakeCallbackAPIVersion,
            Client=fake_client_ctor,
        )
        fake_paho_mqtt = types.SimpleNamespace(client=fake_client_mod)
        fake_paho = types.SimpleNamespace(mqtt=fake_paho_mqtt)

        source = MqttSource({
            "host": "broker.local",
            "topic": "pm/#",
            "qos": 1,
            "client_id": "tram-sub",
            "reconnect_min_delay": 2,
            "reconnect_max_delay": 60,
        })
        source._stop_event.set()

        with patch.dict(
            sys.modules,
            {"paho": fake_paho, "paho.mqtt": fake_paho_mqtt, "paho.mqtt.client": fake_client_mod},
        ):
            list(source.read())

        assert captured_kwargs["callback_api_version"] == "v2-sentinel"
        assert captured_kwargs["client_id"] == "tram-sub"
        fake_client.reconnect_delay_set.assert_called_once_with(min_delay=2, max_delay=60)

        # Invoke VERSION2 5-argument on_connect and on_disconnect signatures
        fake_client.on_connect(fake_client, None, MagicMock(), 0, None)
        fake_client.subscribe.assert_called_once_with("pm/#", qos=1)

        source._stop_event.clear()
        with caplog.at_level(logging.WARNING, logger="tram.connectors.mqtt.source"):
            fake_client.on_disconnect(fake_client, None, MagicMock(), 7, None)
        assert "disconnected unexpectedly" in caplog.text

    def test_callback_api_version_fallback_when_absent(self):
        import types

        fake_client = MagicMock()
        captured_kwargs: dict = {}

        def fake_client_ctor(**kwargs):
            captured_kwargs.update(kwargs)
            return fake_client

        fake_client_mod = types.SimpleNamespace(Client=fake_client_ctor)
        fake_paho_mqtt = types.SimpleNamespace(client=fake_client_mod)
        fake_paho = types.SimpleNamespace(mqtt=fake_paho_mqtt)

        source = MqttSource({"host": "broker.local", "topic": "pm/#", "client_id": "c1"})
        with patch.dict(
            sys.modules,
            {"paho": fake_paho, "paho.mqtt": fake_paho_mqtt, "paho.mqtt.client": fake_client_mod},
        ):
            client = source._get_mqtt_client()

        assert client is fake_client
        assert "callback_api_version" not in captured_kwargs
        assert captured_kwargs["client_id"] == "c1"

    @pytest.mark.parametrize("bad_qos", [-1, 3, 99])
    def test_invalid_qos_rejected_in_models_and_connectors(self, bad_qos):
        from pydantic import ValidationError

        from tram.models.pipeline import MqttSinkConfig, MqttSourceConfig

        with pytest.raises(ValidationError):
            MqttSourceConfig(type="mqtt", host="h", topic="t", qos=bad_qos)
        with pytest.raises(ValidationError):
            MqttSinkConfig(type="mqtt", host="h", topic="t", qos=bad_qos)
        with pytest.raises(SourceError, match="qos"):
            MqttSource({"host": "h", "topic": "t", "qos": bad_qos})
        with pytest.raises(SinkError, match="qos"):
            MqttSink({"host": "h", "topic": "t", "qos": bad_qos})

    def test_source_stop_unblocks_read_and_disconnects(self):
        import threading
        import time

        mock_client = MagicMock()
        source = MqttSource({"host": "localhost", "topic": "test/#"})
        done = threading.Event()

        def reader():
            with patch.object(source, "_get_mqtt_client", return_value=mock_client):
                list(source.read())
            done.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.05)
        source.stop()
        assert done.wait(timeout=2.0), "MqttSource.stop() did not unblock read()"
        t.join(timeout=1.0)
        mock_client.disconnect.assert_called()
        mock_client.loop_stop.assert_called()

    def test_sink_reuses_persistent_client_and_closes_cleanly(self):
        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_result.is_published.return_value = True
        mock_client.publish.return_value = mock_result

        sink = MqttSink({"host": "localhost", "topic": "out", "publish_timeout_seconds": 12.5})
        with patch.object(sink, "_get_mqtt_client", return_value=mock_client) as factory:
            sink.write(b"m1", {})
            sink.write(b"m2", {})
            assert factory.call_count == 1
            assert mock_client.connect.call_count == 1
            assert mock_client.loop_start.call_count == 1
            assert mock_result.wait_for_publish.call_count == 2
            mock_result.wait_for_publish.assert_called_with(timeout=12.5)
            sink.close()

        mock_client.loop_stop.assert_called_once()
        mock_client.disconnect.assert_called_once()

    def test_sink_reconnects_once_on_stale_connection_failure(self):
        client1 = MagicMock()
        ok_result = MagicMock()
        ok_result.is_published.return_value = True
        client1.publish.side_effect = [ok_result, RuntimeError("broken pipe")]

        client2 = MagicMock()
        client2.publish.return_value = ok_result

        sink = MqttSink({"host": "localhost", "topic": "out"})
        with patch.object(sink, "_get_mqtt_client", side_effect=[client1, client2]) as factory:
            sink.write(b"m1", {})
            sink.write(b"m2", {})
            assert factory.call_count == 2
            sink.close()

        client1.disconnect.assert_called_once()
        client2.disconnect.assert_called_once()

    def test_sink_publish_timeout_raises_sink_error(self):
        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_result.is_published.return_value = False
        mock_client.publish.return_value = mock_result

        sink = MqttSink({"host": "localhost", "topic": "out", "publish_timeout_seconds": 1.5})
        with patch.object(sink, "_get_mqtt_client", return_value=mock_client):
            with pytest.raises(SinkError, match="timed out") as exc_info:
                sink.write(b"data", {})

        assert isinstance(exc_info.value.__cause__, TimeoutError)
        mock_result.wait_for_publish.assert_called_once_with(timeout=1.5)
        mock_client.disconnect.assert_called_once()


    def test_source_exits_cleanly_under_full_bridge_backpressure_on_close(self):
        import os
        import threading
        import time

        with patch.dict(os.environ, {"TRAM_SOURCE_BRIDGE_MAX_COUNT": "1"}):
            source = MqttSource({"host": "localhost", "topic": "test/#"})

        mock_client = MagicMock()
        producer_started = threading.Event()
        producer_done = threading.Event()
        producer_thread_holder: list[threading.Thread] = []

        def fake_loop_start():
            # Fill queue with 1 item, then block a second on_message in put_cooperative
            msg1 = MagicMock(payload=b"first", topic="test/1", qos=0)
            msg2 = MagicMock(payload=b"second", topic="test/2", qos=0)
            mock_client.on_message(mock_client, None, msg1)

            def blocked_callback():
                producer_started.set()
                mock_client.on_message(mock_client, None, msg2)
                producer_done.set()

            t = threading.Thread(target=blocked_callback, daemon=True)
            producer_thread_holder.append(t)
            t.start()

        def fake_loop_stop():
            # Real paho loop_stop() joins its network thread; if stop_event wasn't
            # set first and passed to put_cooperative, this would deadlock.
            if producer_thread_holder:
                producer_thread_holder[0].join(timeout=2.0)

        mock_client.loop_start.side_effect = fake_loop_start
        mock_client.loop_stop.side_effect = fake_loop_stop

        with patch.object(source, "_get_mqtt_client", return_value=mock_client):
            gen = source.read()
            first = next(gen)
            assert first[0] == b"first"
            assert producer_started.wait(timeout=2.0)
            # Refill queue so producer stays blocked until stop_event is set
            source._queue.put_nowait((b"blocker", {}))
            time.sleep(0.05)
            gen.close()

        assert producer_done.wait(timeout=2.0), "on_message deadlocked in put_cooperative"

    def test_reconnect_delay_ordering_rejected(self):
        from pydantic import ValidationError

        from tram.models.pipeline import MqttSourceConfig

        with pytest.raises(ValidationError, match="reconnect_min_delay"):
            MqttSourceConfig(
                type="mqtt",
                host="h",
                topic="t",
                reconnect_min_delay=60,
                reconnect_max_delay=10,
            )
        with pytest.raises(ValueError, match="reconnect_min_delay"):
            MqttSource({
                "host": "h",
                "topic": "t",
                "reconnect_min_delay": 60,
                "reconnect_max_delay": 10,
            })

    def test_sink_nonzero_publish_rc_raises_sink_error(self):
        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_result.rc = 4  # MQTT_ERR_NO_CONN
        mock_client.publish.return_value = mock_result

        sink = MqttSink({"host": "localhost", "topic": "out"})
        with patch.object(sink, "_get_mqtt_client", return_value=mock_client):
            with pytest.raises(SinkError, match="rc=4") as exc_info:
                sink.write(b"data", {})

        assert isinstance(exc_info.value.__cause__, RuntimeError)
        mock_result.wait_for_publish.assert_not_called()
