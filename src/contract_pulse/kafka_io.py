"""The real `Source` and `Sink`: Apache Kafka through the confluent-kafka client.

This is the only module that imports the client library.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from confluent_kafka import (
    OFFSET_BEGINNING,
    OFFSET_END,
    Consumer,
    KafkaError,
    KafkaException,
    Producer,
    TopicPartition,
)
from confluent_kafka.admin import AdminClient
from confluent_kafka.cimpl import NewTopic

from contract_pulse.config import KafkaSettings
from contract_pulse.stages import Message

METADATA_TIMEOUT_S = 20.0
FLUSH_TIMEOUT_S = 30.0
READ_TO_END_TIMEOUT_S = 120.0


def ensure_topics(kafka: KafkaSettings, topics: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Create the topics that do not exist yet.

    Returns (created, missing): the names it created, and the names that still
    do not exist because this user may not create topics. On a shared cluster
    the topics are often made by hand; then this only finds out what is there.

    One partition each: a stage is one reader, and one partition keeps the
    messages in order. The replication factor is the cluster's default.
    """
    admin = AdminClient(kafka.client_config())
    existing = set(admin.list_topics(timeout=METADATA_TIMEOUT_S).topics)
    wanted = [topic for topic in topics if topic not in existing]
    if not wanted:
        return [], []
    futures = admin.create_topics(
        [NewTopic(topic, num_partitions=1, replication_factor=-1) for topic in wanted]
    )
    created: list[str] = []
    missing: list[str] = []
    for topic, future in futures.items():
        try:
            future.result(timeout=METADATA_TIMEOUT_S)
            created.append(topic)
        except KafkaException as error:
            code = error.args[0].code()
            if code == KafkaError.TOPIC_AUTHORIZATION_FAILED:
                missing.append(topic)
            elif code != KafkaError.TOPIC_ALREADY_EXISTS:
                raise
    return created, missing


def partition_count(kafka: KafkaSettings, topic: str) -> int:
    """How many partitions a topic has (0 if it does not exist)."""
    metadata = AdminClient(kafka.client_config()).list_topics(topic, timeout=METADATA_TIMEOUT_S)
    return len(metadata.topics[topic].partitions)


def _message(record: Any) -> Message:
    return Message(
        topic=record.topic() or "",
        key=(record.key() or b"").decode("utf-8", "replace"),
        value=(record.value() or b"").decode("utf-8", "replace"),
        partition=record.partition() or 0,
        offset=offset if (offset := record.offset()) is not None else -1,
    )


class KafkaSource:
    """Reads one topic.

    With `replay=True` it reads the whole topic from the first message on
    every start, and saves no position. A stage that keeps state uses this:
    its state is rebuilt from the log. With `replay=False` it reads as a
    consumer group and continues where it stopped. With `from_end=True` (and
    `replay=True`) it skips what is already in the topic and reads only new
    messages: right for a live view of positions.
    """

    def __init__(
        self,
        kafka: KafkaSettings,
        topic: str,
        group: str,
        *,
        replay: bool,
        from_end: bool = False,
    ) -> None:
        self._replay = replay
        self._consumer = Consumer(
            {
                **kafka.client_config(),
                "group.id": group,
                "enable.auto.commit": False,
                "auto.offset.reset": "earliest",
            }
        )
        if replay:
            # A topic made a moment ago can take a few seconds to show its partitions.
            deadline = time.monotonic() + METADATA_TIMEOUT_S
            while True:
                metadata = self._consumer.list_topics(topic, timeout=METADATA_TIMEOUT_S)
                partitions = metadata.topics[topic].partitions
                if partitions:
                    break
                if time.monotonic() >= deadline:
                    self._consumer.close()
                    raise RuntimeError(f"topic {topic} does not exist")
                time.sleep(0.5)
            self._consumer.assign(
                [
                    TopicPartition(topic, partition, OFFSET_END if from_end else OFFSET_BEGINNING)
                    for partition in partitions
                ]
            )
        else:
            self._consumer.subscribe([topic])

    def poll(self, max_messages: int, timeout_s: float) -> list[Message]:
        messages: list[Message] = []
        for record in self._consumer.consume(num_messages=max_messages, timeout=timeout_s):
            error = record.error()
            if error is not None:
                if error.code() == KafkaError._PARTITION_EOF:
                    continue
                raise KafkaException(error)
            messages.append(_message(record))
        return messages

    def commit(self) -> None:
        if not self._replay:
            self._consumer.commit(asynchronous=False)

    def close(self) -> None:
        self._consumer.close()


def drain(
    poll: Callable[[], list[Message | int]],
    partitions: set[int],
    *,
    timeout_s: float = READ_TO_END_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
) -> list[Message]:
    """Collect messages until every partition has said that its end is reached.

    `poll` gives messages, and the number of a partition when the reader has
    come to the end of that partition. An empty poll does not end the reading:
    a slow first answer of the broker must not look like an empty topic.
    Raises RuntimeError when the ends are not reached in time.
    """
    left = set(partitions)
    messages: list[Message] = []
    deadline = clock() + timeout_s
    while left:
        if clock() >= deadline:
            raise RuntimeError(f"the end of the topic was not reached in {timeout_s:.0f} s")
        for item in poll():
            if isinstance(item, Message):
                if item.partition in left:
                    messages.append(item)  # what comes after the end is not part of the reading
            else:
                left.discard(item)
    return messages


def read_to_end(kafka: KafkaSettings, topic: str, group: str) -> list[Message]:
    """Every message a topic holds now, from the first kept one to the end of each partition."""
    consumer = Consumer(
        {
            **kafka.client_config(),
            "group.id": group,
            "enable.auto.commit": False,
            "enable.partition.eof": True,
        }
    )
    try:
        partitions = set(
            consumer.list_topics(topic, timeout=METADATA_TIMEOUT_S).topics[topic].partitions
        )
        if not partitions:
            raise RuntimeError(f"topic {topic} does not exist")
        consumer.assign([TopicPartition(topic, p, OFFSET_BEGINNING) for p in partitions])

        def poll() -> list[Message | int]:
            items: list[Message | int] = []
            for record in consumer.consume(num_messages=1000, timeout=1.0):
                error = record.error()
                if error is None:
                    items.append(_message(record))
                elif error.code() == KafkaError._PARTITION_EOF:
                    items.append(record.partition() or 0)
                else:
                    raise KafkaException(error)
            return items

        return drain(poll, partitions)
    finally:
        consumer.close()


class KafkaSink:
    """Writes messages. `flush` returns only when the broker has them all."""

    def __init__(self, kafka: KafkaSettings) -> None:
        self._producer = Producer(
            {**kafka.client_config(), "enable.idempotence": True, "linger.ms": 20}
        )
        self._failure: KafkaError | None = None

    def _delivered(self, error: KafkaError | None, _record: object) -> None:
        if error is not None and self._failure is None:
            self._failure = error

    def send(self, message: Message) -> None:
        while True:
            try:
                self._producer.produce(
                    message.topic,
                    key=message.key.encode("utf-8"),
                    value=message.value.encode("utf-8"),
                    on_delivery=self._delivered,
                )
                break
            except BufferError:  # the local queue is full: let it drain, then try again
                self._producer.poll(0.5)
        self._producer.poll(0)

    def flush(self) -> None:
        left = self._producer.flush(FLUSH_TIMEOUT_S)
        if self._failure is not None:
            raise KafkaException(self._failure)
        if left:
            raise RuntimeError(f"{left} messages were not delivered in {FLUSH_TIMEOUT_S} seconds")
