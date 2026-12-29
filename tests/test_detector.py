"""偵測器的軟體版：和 FPGA 的模擬向量逐位元比對，並確認分塊處理的結果與整段相同。不需要裝置。

模擬向量在旁邊的 iWave_bladeRF2_rx_FPGA（v1.1.0 以後的分支）的 git 紀錄內，沒有這個 repo 時略過那幾項。
"""

import functools
import json
import subprocess
import unittest
import zlib
from pathlib import Path

import numpy as np

from bladerf_monitor import detector as d

FPGA_REPO = Path(__file__).resolve().parents[2] / "iWave_bladeRF2_rx_FPGA"
SEGMENTS = "tests/data/sim"
WHOLE = (0, 1 << 40)


@functools.lru_cache
def vector(name: str):
    """(IQ, 模型的結果, RTL 輸出的字)；從 git 物件讀，不受目前簽出的分支影響。"""
    def show(file):
        path = f"{SEGMENTS}/{name}/{file}"
        commit = subprocess.run(["git", "-C", FPGA_REPO, "log", "--all", "-1", "--diff-filter=AM", "--format=%H", "--", path],
                                capture_output=True, text=True).stdout.strip()
        done = subprocess.run(["git", "-C", FPGA_REPO, "show", f"{commit}:{path}"], capture_output=True)
        if not commit or done.returncode:
            raise unittest.SkipTest(f"找不到 {name} 的模擬向量")
        return done.stdout
    try:
        raw = np.frombuffer(show("in.bin"), np.int16).reshape(-1, 2)
    except FileNotFoundError as exc:
        raise unittest.SkipTest("沒有 git") from exc
    return raw, json.loads(show("model.json")), [int(line, 16) for line in show("rtl_out_words.txt").split()]


def rtl_frames(words, kind):
    """RTL 輸出內某種 frame 的 (來源, w1, w2, payload)。"""
    out, i = [], 0
    while i + 3 <= len(words):
        w0 = words[i]
        assert w0 >> 24 == 0xD5
        size = w0 & 0xFFFF
        if w0 >> 20 & 15 == kind:
            out.append((w0 >> 16 & 15, words[i + 1], words[i + 2], words[i + 3:i + 3 + size]))
        i += 3 + size
    return out


def rtl_windows(words, kind):
    """把 RTL 的分塊組回視窗：[(來源, w1, (n, 2) int8)]。"""
    groups = {}
    for source, w1, w2, payload in rtl_frames(words, kind):
        groups.setdefault((source, w2 >> 16), []).append((w2 >> 8 & 255, w1, payload))
    out = []
    for (source, _), chunks in sorted(groups.items()):
        chunks.sort()
        data = np.array([w for c in chunks for w in c[2]], np.uint32).tobytes()
        out.append((source, chunks[0][1], np.frombuffer(data, np.int8).reshape(-1, 2)))
    return out


class RtlVectorTest(unittest.TestCase):
    def test_dji_matches_the_rtl(self):
        raw, model, words = vector("f76_dji")
        found = []
        for channel, mhz in enumerate((2414.5, 2429.5, 2444.5, 2459.5)):
            step = d.Receiver("dji", channel, mhz, 2437.0).step
            ((xi, xq),) = d.downconvert(raw, step, [(5, model["shift"])])
            items, candidates = d.detect_dji(xi, xq, channel, 0, WHOLE)
            self.assertEqual(candidates, len(model["channels"][str(channel)]["candidates"]))
            found += [(c.channel, round(c.time_s * d.NARROW_HZ), c.window) for c in d.Sequencer().accept(items)]
        expected = [(int(c), b["start"] - d.DJI_PRE, np.array(b["window"]).T)
                    for c, ch in model["channels"].items() for b in ch["bursts"]]
        self.assertEqual([f[:2] for f in found], [e[:2] for e in expected])
        rtl = rtl_windows(words, 1)
        self.assertEqual(len(rtl), len(found))
        for (channel, _, window), (_, _, reference), (source, _, sent) in zip(found, expected, rtl):
            self.assertEqual(channel, source)
            self.assertTrue(np.array_equal(window, reference))
            self.assertTrue(np.array_equal(window[:len(sent)], sent))

    def test_dsss_matches_the_rtl(self):
        raw, model, words = vector("f76_dsss")
        ((xi, xq),) = d.downconvert(raw, d.Receiver("wifi", 6, 2437.0, 2437.0).step, [(5, 15)])   # 模擬檔是用 15 產生的
        found = d.Sequencer().accept(d.detect_dsss(xi, xq, 6, 0, WHOLE))
        self.assertEqual(len(found), model["dsss"]["sfd_hits"] - model["dsss"]["busy_skipped"])
        frames = [c.psdu for c in found if c.info.get("odid")]
        self.assertEqual([p.hex() for p in frames], [f["psdu"] for f in model["dsss"]["frames"]])
        sent = [np.array(p, np.uint32).tobytes()[:w2 & 0xFFFF] for _, _, w2, p in rtl_frames(words, 4)]
        self.assertEqual(frames, sent)

    def test_ofdm_matches_the_rtl(self):
        raw, model, words = vector("f76_ofdm")
        ((xi, xq),) = d.downconvert(raw, d.Receiver("wifi", 1, 2412.0, 2437.0).step, [(3, 12)])   # 模擬檔是用 12 產生的
        items, runs = d.detect_ofdm(xi, xq, 1, 0, WHOLE)
        self.assertEqual(runs, model["ofdm"]["runs_ok"])
        found = d.Sequencer().accept(items)
        self.assertEqual([round(c.time_s * d.WIDE_HZ) for c in found], model["ofdm"]["starts"])
        whole = [(c.window, np.array(w).T, sent) for c, w, (_, _, sent) in zip(found, model["ofdm"]["data"], rtl_windows(words, 5))
                 if c.window is not None]
        self.assertGreaterEqual(len(whole), 9)
        for window, reference, sent in whole:
            self.assertTrue(np.array_equal(window, reference))
            self.assertTrue(np.array_equal(window[:len(sent)], sent))


def noise(count, rms, seed=0):
    return np.random.default_rng(seed).normal(0, rms / np.sqrt(2), (count, 2))


def place(target, burst, at, mhz_offset, amplitude):
    """把基頻波形（76.8 MS/s 複數）移到某個頻差，加進 (n, 2) 的 IQ。"""
    n = np.arange(at, at + len(burst))
    moved = burst * amplitude * np.exp(2j * np.pi * mhz_offset * 1e6 * n / d.RATE_HZ)
    target[at:at + len(burst), 0] += moved.real
    target[at:at + len(burst), 1] += moved.imag


def dji_burst():
    """只有兩個 ZC 符號的 DJI 封包（能通過偵測，內容解不開），內插到 76.8 MS/s。"""
    narrow = np.zeros(d.DJI_WINDOW, complex)
    for root, end in ((600, 4391), (147, 4391 + 2 * 1096)):
        symbol = d.zc_symbol(root)
        narrow[end - 1023 - 72:end + 1] = np.concatenate([symbol[-72:], symbol])
    spectrum = np.fft.fft(narrow)
    wide = np.zeros(len(narrow) * 5, complex)
    half = len(narrow) // 2
    wide[:half], wide[-half:] = spectrum[:half], spectrum[half:]
    burst = np.fft.ifft(wide)
    return burst / np.sqrt(np.mean(np.abs(burst[4391 * 5 - 5000:4391 * 5]) ** 2))


def dsss_frame(psdu):
    """802.11b 1 Mbit/s 長前導，76.8 MS/s。"""
    header = bytes([0x0A, 0x04]) + (len(psdu) * 8).to_bytes(2, "little") + bytes(2)
    bits = [1] * 128 + [(0xF3A0 >> i) & 1 for i in range(16)]
    bits += np.unpackbits(np.frombuffer(header + psdu, np.uint8), bitorder="little").tolist()
    state, phase, signs = [1, 1, 0, 1, 1, 0, 0], 1, []
    for bit in bits:
        scrambled = bit ^ state[3] ^ state[6]
        state = [scrambled, *state[:6]]
        phase = -phase if scrambled else phase
        signs.append(phase)
    barker = np.array([1, -1, 1, 1, -1, 1, 1, 1, -1, -1, -1])
    chips = (np.array(signs)[:, None] * barker[None, :]).reshape(-1)
    return chips[(np.arange(int(len(bits) * 76.8)) * 11 / 76.8).astype(int)].astype(complex)


class BlockTest(unittest.TestCase):
    """自己合成的訊號；封包刻意跨過區塊的邊界。"""

    @classmethod
    def setUpClass(cls):
        cls.receivers = [d.Receiver("dji", 0, 2414.5, 2437.0), d.Receiver("wifi", 6, 2437.0, 2437.0, dsss=True, ofdm=True)]
        body = bytes(range(60)) + d._SIGNATURES[0] + bytes(range(40))
        cls.psdu = body + zlib.crc32(body).to_bytes(4, "little")
        cls.size = 16 * d.ALIGN
        cls.total = 5 * cls.size + 4321
        iq = noise(cls.total, 12.0)
        burst = dji_burst()
        cls.dji_at = [cls.size - 20_000, 3 * cls.size - 4391 * 5 - 5]
        for at in cls.dji_at:
            place(iq, burst, at, -22.5, 60)
        frame = dsss_frame(cls.psdu)      # 方波晶片的取樣相位要選過：先鎖定到差的相位時整個 frame 會被放棄（FPGA 也是）
        cls.dsss_at = [100_035, 2 * cls.size - 145 * 77]
        for at in cls.dsss_at:
            place(iq, frame, at, 0.0, 150)
        cls.raw = np.clip(np.rint(iq), -2048, 2047).astype(np.int16)

    def scan(self, size):
        order, out = d.Sequencer(), []
        for start, stop, own in d.blocks(self.total, size):
            out += order.accept(d.scan_block(self.raw[start:stop], start, own, self.receivers)[0])
        return sorted(((c.phy, c.order, round(c.time_s * 1e6, 3), c.psdu,
                        None if c.window is None else c.window.tobytes()) for c in out), key=lambda c: c[:2])

    def test_finds_what_was_put_in(self):
        found = self.scan(self.total)
        dji = [c[2] for c in found if c[0] == "dji"]
        for at, got in zip(self.dji_at, dji, strict=True):
            self.assertLess(abs(got - (at / 76.8 - d.DJI_PRE / 15.36)), 1.0)
        self.assertEqual([c[3] for c in found if c[0] == "dsss" and c[3]], [self.psdu] * 2)

    def test_blocks_give_the_same_result_as_one_pass(self):
        self.assertEqual(self.scan(self.size), self.scan(self.total))

    def test_unaligned_block_and_odd_offset_are_rejected(self):
        with self.assertRaises(ValueError):
            d.scan_block(self.raw, 100, (100, 200), self.receivers)
        with self.assertRaises(ValueError):
            d.Receiver("dji", 0, 2414.51, 2437.0).step


if __name__ == "__main__":
    unittest.main()
