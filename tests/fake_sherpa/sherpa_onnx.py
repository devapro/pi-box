"""Stands in for the real package in the recognition process: the length of the recording selects what happens."""
import os
import time


class Stream:
    def accept_waveform(self, rate, samples):
        self.samples = samples


class OfflineRecognizer:
    @classmethod
    def from_transducer(cls, **options):
        assert os.path.isfile(options["encoder"])
        return cls()

    def create_stream(self):
        return Stream()

    def decode_stream(self, stream):
        print("native code prints this to stdout", flush=True)
        match len(stream.samples):
            case 1:
                os._exit(3)
            case 2:
                raise RuntimeError("bad audio")
            case 3:
                time.sleep(30)
        stream.result = type("Result", (), {"text": f" Привет из процесса {os.getpid()} "})
