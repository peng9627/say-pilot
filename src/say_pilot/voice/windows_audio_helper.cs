using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace SayPilotAudio
{
    internal static class Native
    {
        [StructLayout(LayoutKind.Sequential, Pack = 1)]
        internal struct WaveFormatEx
        {
            public ushort wFormatTag;
            public ushort nChannels;
            public uint nSamplesPerSec;
            public uint nAvgBytesPerSec;
            public ushort nBlockAlign;
            public ushort wBitsPerSample;
            public ushort cbSize;
        }

        [StructLayout(LayoutKind.Sequential)]
        internal struct WaveHdr
        {
            public IntPtr lpData;
            public uint dwBufferLength;
            public uint dwBytesRecorded;
            public IntPtr dwUser;
            public uint dwFlags;
            public uint dwLoops;
            public IntPtr lpNext;
            public IntPtr reserved;
        }

        internal const uint WaveMapper = 0xFFFFFFFFu;
        internal const uint CallbackEvent = 0x00050000u;
        internal const uint WhdrDone = 0x00000001u;
        internal const uint WhdrPrepared = 0x00000002u;

        [DllImport("winmm.dll")]
        internal static extern uint waveInGetNumDevs();

        [DllImport("winmm.dll")]
        internal static extern uint waveOutGetNumDevs();

        [DllImport("winmm.dll")]
        internal static extern uint waveInOpen(
            out IntPtr hwi, UIntPtr uDeviceID, ref WaveFormatEx format,
            IntPtr callback, IntPtr instance, uint flags);

        [DllImport("winmm.dll")]
        internal static extern uint waveInPrepareHeader(IntPtr hwi, IntPtr header, uint size);

        [DllImport("winmm.dll")]
        internal static extern uint waveInUnprepareHeader(IntPtr hwi, IntPtr header, uint size);

        [DllImport("winmm.dll")]
        internal static extern uint waveInAddBuffer(IntPtr hwi, IntPtr header, uint size);

        [DllImport("winmm.dll")]
        internal static extern uint waveInStart(IntPtr hwi);

        [DllImport("winmm.dll")]
        internal static extern uint waveInStop(IntPtr hwi);

        [DllImport("winmm.dll")]
        internal static extern uint waveInReset(IntPtr hwi);

        [DllImport("winmm.dll")]
        internal static extern uint waveInClose(IntPtr hwi);

        [DllImport("winmm.dll")]
        internal static extern uint waveOutOpen(
            out IntPtr hwo, UIntPtr uDeviceID, ref WaveFormatEx format,
            IntPtr callback, IntPtr instance, uint flags);

        [DllImport("winmm.dll")]
        internal static extern uint waveOutPrepareHeader(IntPtr hwo, IntPtr header, uint size);

        [DllImport("winmm.dll")]
        internal static extern uint waveOutUnprepareHeader(IntPtr hwo, IntPtr header, uint size);

        [DllImport("winmm.dll")]
        internal static extern uint waveOutWrite(IntPtr hwo, IntPtr header, uint size);

        [DllImport("winmm.dll")]
        internal static extern uint waveOutReset(IntPtr hwo);

        [DllImport("winmm.dll")]
        internal static extern uint waveOutClose(IntPtr hwo);

        [DllImport("kernel32.dll", SetLastError = true)]
        internal static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    }

    internal static class Json
    {
        private static readonly object EmitLock = new object();

        public static string Escape(string value)
        {
            if (value == null) return "";
            var builder = new StringBuilder(value.Length + 8);
            foreach (char ch in value)
            {
                switch (ch)
                {
                    case '\\': builder.Append("\\\\"); break;
                    case '"': builder.Append("\\\""); break;
                    case '\n': builder.Append("\\n"); break;
                    case '\r': builder.Append("\\r"); break;
                    case '\t': builder.Append("\\t"); break;
                    default:
                        if (ch < 0x20) builder.Append("\\u").Append(((int)ch).ToString("x4"));
                        else builder.Append(ch);
                        break;
                }
            }
            return builder.ToString();
        }

        public static string Quote(string value)
        {
            return "\"" + Escape(value) + "\"";
        }

        public static string Field(string key, string value)
        {
            return Quote(key) + ":" + Quote(value ?? "");
        }

        public static string Bool(string key, bool value)
        {
            return Quote(key) + ":" + (value ? "true" : "false");
        }

        public static string Number(string key, double value)
        {
            return Quote(key) + ":" + value.ToString("0.###", CultureInfo.InvariantCulture);
        }

        public static string Object(params string[] fields)
        {
            return "{" + string.Join(",", fields) + "}";
        }

        public static void Emit(string json)
        {
            lock (EmitLock)
            {
                Console.Out.WriteLine(json);
                Console.Out.Flush();
            }
        }

        public static Dictionary<string, string> ParseFlat(string text)
        {
            var result = new Dictionary<string, string>();
            int index = 0;
            SkipSpace(text, ref index);
            if (index >= text.Length || text[index] != '{') return result;
            index++;
            while (index < text.Length)
            {
                SkipSpace(text, ref index);
                if (index >= text.Length || text[index] == '}') break;
                if (text[index] != '"') break;
                string key = ReadString(text, ref index);
                SkipSpace(text, ref index);
                if (index < text.Length && text[index] == ':') index++;
                SkipSpace(text, ref index);
                if (index < text.Length && text[index] == '"')
                {
                    result[key] = ReadString(text, ref index);
                }
                else
                {
                    int start = index;
                    while (index < text.Length && text[index] != ',' && text[index] != '}')
                        index++;
                    result[key] = text.Substring(start, index - start).Trim();
                }
                SkipSpace(text, ref index);
                if (index < text.Length && text[index] == ',') index++;
            }
            return result;
        }

        private static void SkipSpace(string text, ref int index)
        {
            while (index < text.Length && char.IsWhiteSpace(text[index])) index++;
        }

        private static string ReadString(string text, ref int index)
        {
            var builder = new StringBuilder();
            index++;
            while (index < text.Length)
            {
                char ch = text[index++];
                if (ch == '"') break;
                if (ch != '\\')
                {
                    builder.Append(ch);
                    continue;
                }
                if (index >= text.Length) break;
                char escaped = text[index++];
                switch (escaped)
                {
                    case '"': builder.Append('"'); break;
                    case '\\': builder.Append('\\'); break;
                    case '/': builder.Append('/'); break;
                    case 'n': builder.Append('\n'); break;
                    case 'r': builder.Append('\r'); break;
                    case 't': builder.Append('\t'); break;
                    case 'u':
                        if (index + 4 <= text.Length)
                        {
                            string hex = text.Substring(index, 4);
                            index += 4;
                            int code;
                            if (int.TryParse(hex, NumberStyles.HexNumber,
                                    CultureInfo.InvariantCulture, out code))
                                builder.Append((char)code);
                        }
                        break;
                    default: builder.Append(escaped); break;
                }
            }
            return builder.ToString();
        }
    }

    internal sealed class EchoCanceller
    {
        private const int Taps = 2048;
        private const double Mu = 0.35;
        private const double Epsilon = 1e-4;
        private readonly double[] _coefficients = new double[Taps];
        private readonly double[] _history = new double[Taps];
        private int _position;
        private double _energy;
        private long _samples;

        public short[] Process(short[] microphone, short[] reference)
        {
            int count = microphone.Length;
            var output = new short[count];
            for (int sample = 0; sample < count; sample++)
            {
                double refValue = reference != null && sample < reference.Length
                    ? reference[sample] / 32768.0 : 0.0;
                double old = _history[_position];
                _history[_position] = refValue;
                _energy += refValue * refValue - old * old;
                if (_energy < 0.0) _energy = 0.0;

                double predicted = 0.0;
                int cursor = _position;
                for (int tap = 0; tap < Taps; tap++)
                {
                    predicted += _coefficients[tap] * _history[cursor];
                    cursor--;
                    if (cursor < 0) cursor = Taps - 1;
                }

                double micValue = microphone[sample] / 32768.0;
                double error = micValue - predicted;
                if (_energy > 1e-7)
                {
                    double step = Mu;
                    if (_samples > 8000 && Math.Abs(error) > 2.0 * Math.Abs(predicted) + 0.05)
                        step *= 0.1;
                    double scale = step * error / (_energy + Epsilon);
                    cursor = _position;
                    for (int tap = 0; tap < Taps; tap++)
                    {
                        double updated = _coefficients[tap] + scale * _history[cursor];
                        if (updated > 2.0) updated = 2.0;
                        else if (updated < -2.0) updated = -2.0;
                        _coefficients[tap] = updated;
                        cursor--;
                        if (cursor < 0) cursor = Taps - 1;
                    }
                }
                if (error > 1.0) error = 1.0;
                else if (error < -1.0) error = -1.0;
                output[sample] = (short)Math.Round(error * 32767.0);
                _samples++;
                _position++;
                if (_position >= Taps) _position = 0;
            }
            return output;
        }
    }

    internal sealed class AudioData
    {
        public short[] Samples;
    }

    internal static class Wav
    {
        public static AudioData Read(string path)
        {
            byte[] bytes = File.ReadAllBytes(path);
            if (bytes.Length < 44 || Encoding.ASCII.GetString(bytes, 0, 4) != "RIFF"
                || Encoding.ASCII.GetString(bytes, 8, 4) != "WAVE")
                throw new InvalidDataException("不是有效的 WAV 文件");
            int position = 12;
            int format = 0, channels = 0, rate = 0, bits = 0;
            int dataOffset = -1, dataSize = 0;
            while (position + 8 <= bytes.Length)
            {
                string chunkId = Encoding.ASCII.GetString(bytes, position, 4);
                int chunkSize = BitConverter.ToInt32(bytes, position + 4);
                position += 8;
                if (chunkSize < 0 || position + chunkSize > bytes.Length) chunkSize = bytes.Length - position;
                if (chunkId == "fmt " && chunkSize >= 16)
                {
                    format = BitConverter.ToUInt16(bytes, position);
                    channels = BitConverter.ToUInt16(bytes, position + 2);
                    rate = BitConverter.ToInt32(bytes, position + 4);
                    bits = BitConverter.ToUInt16(bytes, position + 14);
                }
                else if (chunkId == "data")
                {
                    dataOffset = position;
                    dataSize = chunkSize;
                    break;
                }
                position += chunkSize + (chunkSize & 1);
            }
            if (format != 1 || bits != 16 || channels < 1 || rate < 4000 || dataOffset < 0)
                throw new InvalidDataException("只支持 PCM16 WAV 音频");
            int frames = dataSize / (channels * 2);
            var mono = new short[frames];
            for (int frame = 0; frame < frames; frame++)
            {
                int sum = 0;
                int offset = dataOffset + frame * channels * 2;
                for (int channel = 0; channel < channels; channel++)
                    sum += BitConverter.ToInt16(bytes, offset + channel * 2);
                mono[frame] = (short)(sum / channels);
            }
            if (rate != 16000) mono = Resample(mono, rate, 16000);
            return new AudioData { Samples = mono };
        }

        private static short[] Resample(short[] input, int fromRate, int toRate)
        {
            if (input.Length == 0) return input;
            int length = (int)Math.Round(input.Length * (double)toRate / fromRate);
            var output = new short[length];
            double ratio = (double)fromRate / toRate;
            for (int index = 0; index < length; index++)
            {
                double source = index * ratio;
                int left = (int)source;
                if (left >= input.Length - 1)
                {
                    output[index] = input[input.Length - 1];
                    continue;
                }
                double fraction = source - left;
                output[index] = (short)Math.Round(input[left] * (1.0 - fraction)
                    + input[left + 1] * fraction);
            }
            return output;
        }
    }

    internal sealed class ReferenceQueue
    {
        private readonly object _lock = new object();
        private readonly Queue<short[]> _chunks = new Queue<short[]>();
        private const int MaxChunks = 100;

        public void Enqueue(short[] chunk)
        {
            lock (_lock)
            {
                if (_chunks.Count >= MaxChunks) _chunks.Clear();
                _chunks.Enqueue(chunk);
            }
        }

        public short[] Take(int length)
        {
            lock (_lock)
            {
                if (_chunks.Count > 0)
                {
                    short[] chunk = _chunks.Dequeue();
                    if (chunk.Length == length) return chunk;
                    var adjusted = new short[length];
                    Array.Copy(chunk, adjusted, Math.Min(chunk.Length, length));
                    return adjusted;
                }
            }
            return new short[length];
        }

        public void Clear()
        {
            lock (_lock) _chunks.Clear();
        }
    }

    internal sealed class AudioSession
    {
        private const int SampleRate = 16000;
        private const int ChunkSamples = 320;
        private const int ChunkBytes = ChunkSamples * 2;
        private const int CaptureBuffers = 4;
        private static readonly int HeaderSize = Marshal.SizeOf(typeof(Native.WaveHdr));

        private readonly EchoCanceller _aec = new EchoCanceller();
        private readonly ReferenceQueue _reference = new ReferenceQueue();
        private readonly object _playLock = new object();
        private readonly AutoResetEvent _inputEvent = new AutoResetEvent(false);
        private IntPtr _hwi = IntPtr.Zero;
        private IntPtr _headerBase = IntPtr.Zero;
        private IntPtr[] _bufferPointers = new IntPtr[CaptureBuffers];
        private Thread _captureThread;
        private Thread _playbackThread;
        private long _generation;
        private string _playbackId = "";
        private bool _playing;
        private volatile bool _stopping;

        public bool Playing
        {
            get
            {
                lock (_playLock) return _playing;
            }
        }

        public void Start()
        {
            if (Native.waveInGetNumDevs() == 0)
                throw new InvalidOperationException("没有可用的录音设备");
            var format = Format();
            uint result = Native.waveInOpen(out _hwi, new UIntPtr(Native.WaveMapper), ref format,
                _inputEvent.SafeWaitHandle.DangerousGetHandle(), IntPtr.Zero, Native.CallbackEvent);
            if (result != 0)
                throw new InvalidOperationException("无法打开默认录音设备（错误 " + result + "）");
            _headerBase = Marshal.AllocHGlobal(HeaderSize * CaptureBuffers);
            for (int index = 0; index < CaptureBuffers; index++)
            {
                _bufferPointers[index] = Marshal.AllocHGlobal(ChunkBytes);
                IntPtr headerPointer = IntPtr.Add(_headerBase, index * HeaderSize);
                var header = new Native.WaveHdr
                {
                    lpData = _bufferPointers[index],
                    dwBufferLength = ChunkBytes,
                    dwFlags = 0
                };
                Marshal.StructureToPtr(header, headerPointer, false);
                result = Native.waveInPrepareHeader(_hwi, headerPointer, (uint)HeaderSize);
                if (result != 0) throw new InvalidOperationException("无法准备录音缓冲区（错误 " + result + "）");
                result = Native.waveInAddBuffer(_hwi, headerPointer, (uint)HeaderSize);
                if (result != 0) throw new InvalidOperationException("无法提交录音缓冲区（错误 " + result + "）");
            }
            result = Native.waveInStart(_hwi);
            if (result != 0) throw new InvalidOperationException("无法启动录音（错误 " + result + "）");
            _captureThread = new Thread(CaptureLoop) { IsBackground = true, Name = "say-pilot-capture" };
            _captureThread.Start();
        }

        private static Native.WaveFormatEx Format()
        {
            return new Native.WaveFormatEx
            {
                wFormatTag = 1,
                nChannels = 1,
                nSamplesPerSec = SampleRate,
                nAvgBytesPerSec = SampleRate * 2,
                nBlockAlign = 2,
                wBitsPerSample = 16,
                cbSize = 0
            };
        }

        private void CaptureLoop()
        {
            Json.Emit(Json.Object(
                Json.Field("event", "ready"),
                Json.Number("sample_rate", SampleRate),
                Json.Bool("voice_processing", true),
                Json.Bool("aec", true)
            ));
            while (!_stopping)
            {
                uint wait = Native.WaitForSingleObject(
                    _inputEvent.SafeWaitHandle.DangerousGetHandle(), 100);
                if (wait != 0) continue;
                for (int index = 0; index < CaptureBuffers && !_stopping; index++)
                {
                    IntPtr headerPointer = IntPtr.Add(_headerBase, index * HeaderSize);
                    var header = (Native.WaveHdr)Marshal.PtrToStructure(
                        headerPointer, typeof(Native.WaveHdr));
                    if ((header.dwFlags & Native.WhdrDone) == 0) continue;
                    int count = (int)Math.Min(header.dwBytesRecorded, (uint)ChunkBytes);
                    if (count > 0)
                    {
                        var bytes = new byte[count];
                        Marshal.Copy(header.lpData, bytes, 0, count);
                        short[] microphone = BytesToShorts(bytes);
                        short[] reference = _reference.Take(microphone.Length);
                        short[] residual = _aec.Process(microphone, reference);
                        byte[] output = ShortsToBytes(residual);
                        Json.Emit(Json.Object(
                            Json.Field("event", "audio"),
                            Json.Field("pcm", Convert.ToBase64String(output))
                        ));
                    }
                    header.dwFlags = Native.WhdrPrepared;
                    header.dwBytesRecorded = 0;
                    Marshal.StructureToPtr(header, headerPointer, false);
                    Native.waveInAddBuffer(_hwi, headerPointer, (uint)HeaderSize);
                }
            }
        }

        public void BeginSpeak(string id, string path)
        {
            if (string.IsNullOrEmpty(id) || string.IsNullOrEmpty(path))
            {
                Json.Emit(Json.Object(
                    Json.Field("event", "response"),
                    Json.Field("id", id ?? ""),
                    Json.Bool("ok", false),
                    Json.Field("error", "INVALID_REQUEST"),
                    Json.Field("message", "朗读请求缺少音频路径")
                ));
                return;
            }
            Interrupt();
            long generation;
            lock (_playLock)
            {
                generation = ++_generation;
                _playbackId = id;
                _playing = false;
            }
            _playbackThread = new Thread(() => PlaybackThread(path, id, generation))
            {
                IsBackground = true,
                Name = "say-pilot-playback"
            };
            _playbackThread.Start();
        }

        public void Interrupt()
        {
            string current;
            lock (_playLock)
            {
                _generation++;
                current = _playbackId;
                _playbackId = "";
                _playing = false;
            }
            _reference.Clear();
            if (!string.IsNullOrEmpty(current))
            {
                Json.Emit(Json.Object(
                    Json.Field("event", "response"),
                    Json.Field("id", current),
                    Json.Bool("ok", true),
                    Json.Bool("interrupted", true)
                ));
            }
            Json.Emit(Json.Object(Json.Field("event", "interrupted")));
        }

        private void PlaybackThread(string path, string id, long generation)
        {
            AudioData audio;
            try
            {
                audio = Wav.Read(path);
            }
            catch (Exception error)
            {
                Complete(id, generation, false, false, "PLAYBACK_PREPARE_FAILED", error.Message);
                return;
            }
            if (audio.Samples == null || audio.Samples.Length == 0)
            {
                Complete(id, generation, false, false, "PLAYBACK_PREPARE_FAILED", "音频文件为空");
                return;
            }
            IntPtr device = IntPtr.Zero;
            IntPtr buffer = IntPtr.Zero;
            IntPtr headerPointer = IntPtr.Zero;
            var doneEvent = new AutoResetEvent(false);
            bool prepared = false;
            try
            {
                var format = Format();
                uint result = Native.waveOutOpen(out device, new UIntPtr(Native.WaveMapper),
                    ref format, doneEvent.SafeWaitHandle.DangerousGetHandle(), IntPtr.Zero,
                    Native.CallbackEvent);
                if (result != 0)
                {
                    Complete(id, generation, false, false, "PLAYBACK_FAILED",
                        "无法打开默认播放设备（错误 " + result + "）");
                    return;
                }
                buffer = Marshal.AllocHGlobal(ChunkBytes);
                headerPointer = Marshal.AllocHGlobal(HeaderSize);
                var header = new Native.WaveHdr
                {
                    lpData = buffer,
                    dwBufferLength = ChunkBytes,
                    dwFlags = 0
                };
                Marshal.StructureToPtr(header, headerPointer, false);
                result = Native.waveOutPrepareHeader(device, headerPointer, (uint)HeaderSize);
                if (result != 0)
                {
                    Complete(id, generation, false, false, "PLAYBACK_FAILED",
                        "无法准备播放缓冲区（错误 " + result + "）");
                    return;
                }
                prepared = true;
                lock (_playLock)
                {
                    if (_generation != generation || _playbackId != id) return;
                    _playing = true;
                }
                Json.Emit(Json.Object(
                    Json.Field("event", "playback_started"),
                    Json.Field("id", id)
                ));
                int offset = 0;
                while (offset < audio.Samples.Length)
                {
                    if (!IsCurrent(id, generation)) break;
                    int count = Math.Min(ChunkSamples, audio.Samples.Length - offset);
                    var chunk = new short[count];
                    Array.Copy(audio.Samples, offset, chunk, 0, count);
                    _reference.Enqueue(chunk);
                    byte[] bytes = ShortsToBytes(chunk);
                    Marshal.Copy(bytes, 0, buffer, bytes.Length);
                    header = (Native.WaveHdr)Marshal.PtrToStructure(
                        headerPointer, typeof(Native.WaveHdr));
                    header.dwBufferLength = (uint)bytes.Length;
                    header.dwBytesRecorded = 0;
                    header.dwFlags = Native.WhdrPrepared;
                    Marshal.StructureToPtr(header, headerPointer, false);
                    result = Native.waveOutWrite(device, headerPointer, (uint)HeaderSize);
                    if (result != 0)
                    {
                        Complete(id, generation, false, false, "PLAYBACK_FAILED",
                            "写入播放缓冲区失败（错误 " + result + "）");
                        return;
                    }
                    var watch = Stopwatch.StartNew();
                    bool done = false;
                    while (watch.ElapsedMilliseconds < 500)
                    {
                        if (!IsCurrent(id, generation)) break;
                        if (doneEvent.WaitOne(10))
                        {
                            done = true;
                            break;
                        }
                    }
                    if (!IsCurrent(id, generation)) break;
                    if (!done)
                    {
                        Complete(id, generation, false, false, "PLAYBACK_TIMEOUT",
                            "播放设备未在预期时间内完成缓冲区");
                        return;
                    }
                    offset += count;
                }
                if (IsCurrent(id, generation))
                    Complete(id, generation, true, false, "", "");
            }
            catch (Exception error)
            {
                Complete(id, generation, false, false, "PLAYBACK_FAILED", error.Message);
            }
            finally
            {
                if (device != IntPtr.Zero)
                {
                    Native.waveOutReset(device);
                    if (prepared && headerPointer != IntPtr.Zero)
                        Native.waveOutUnprepareHeader(device, headerPointer, (uint)HeaderSize);
                    Native.waveOutClose(device);
                }
                if (buffer != IntPtr.Zero) Marshal.FreeHGlobal(buffer);
                if (headerPointer != IntPtr.Zero) Marshal.FreeHGlobal(headerPointer);
                doneEvent.Dispose();
            }
        }

        private bool IsCurrent(string id, long generation)
        {
            lock (_playLock)
                return !_stopping && _generation == generation && _playbackId == id;
        }

        private void Complete(string id, long generation, bool ok, bool interrupted,
            string error, string message)
        {
            lock (_playLock)
            {
                if (_generation != generation || _playbackId != id) return;
                _playbackId = "";
                _playing = false;
            }
            var fields = new List<string>
            {
                Json.Field("event", "response"),
                Json.Field("id", id),
                Json.Bool("ok", ok),
                Json.Bool("interrupted", interrupted)
            };
            if (!string.IsNullOrEmpty(error)) fields.Add(Json.Field("error", error));
            if (!string.IsNullOrEmpty(message)) fields.Add(Json.Field("message", message));
            Json.Emit(Json.Object(fields.ToArray()));
        }

        public void Shutdown()
        {
            _stopping = true;
            Interrupt();
            if (_hwi != IntPtr.Zero)
            {
                Native.waveInStop(_hwi);
                Native.waveInReset(_hwi);
                if (_headerBase != IntPtr.Zero)
                {
                    for (int index = 0; index < CaptureBuffers; index++)
                    {
                        IntPtr headerPointer = IntPtr.Add(_headerBase, index * HeaderSize);
                        Native.waveInUnprepareHeader(_hwi, headerPointer, (uint)HeaderSize);
                    }
                }
                Native.waveInClose(_hwi);
                _hwi = IntPtr.Zero;
            }
            if (_captureThread != null) _captureThread.Join(500);
            if (_headerBase != IntPtr.Zero)
            {
                Marshal.FreeHGlobal(_headerBase);
                _headerBase = IntPtr.Zero;
            }
            for (int index = 0; index < CaptureBuffers; index++)
            {
                if (_bufferPointers[index] != IntPtr.Zero)
                {
                    Marshal.FreeHGlobal(_bufferPointers[index]);
                    _bufferPointers[index] = IntPtr.Zero;
                }
            }
        }

        private static short[] BytesToShorts(byte[] bytes)
        {
            int count = bytes.Length / 2;
            var output = new short[count];
            Buffer.BlockCopy(bytes, 0, output, 0, count * 2);
            return output;
        }

        private static byte[] ShortsToBytes(short[] samples)
        {
            var bytes = new byte[samples.Length * 2];
            Buffer.BlockCopy(samples, 0, bytes, 0, bytes.Length);
            return bytes;
        }
    }

    internal static class Program
    {
        private static int Main(string[] args)
        {
            Console.OutputEncoding = new UTF8Encoding(false);
            Console.InputEncoding = new UTF8Encoding(false);
            bool selfTest = false;
            bool devices = false;
            int parentPid = 0;
            for (int index = 0; index < args.Length; index++)
            {
                if (args[index] == "--selftest-aec") selfTest = true;
                else if (args[index] == "--devices") devices = true;
                else if (args[index] == "--parent-pid" && index + 1 < args.Length)
                {
                    int.TryParse(args[++index], out parentPid);
                }
            }
            if (devices)
            {
                Json.Emit(Json.Object(
                    Json.Field("event", "devices"),
                    Json.Number("wave_in", Native.waveInGetNumDevs()),
                    Json.Number("wave_out", Native.waveOutGetNumDevs())
                ));
                return 0;
            }
            if (selfTest) return RunSelfTest();

            var session = new AudioSession();
            try
            {
                session.Start();
            }
            catch (Exception error)
            {
                Json.Emit(Json.Object(
                    Json.Field("event", "fatal"),
                    Json.Field("code", "AUDIO_DEVICE_UNAVAILABLE"),
                    Json.Field("message", error.Message),
                    Json.Field("hint", "确认默认麦克风和扬声器可用；也可以把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off")
                ));
                return 2;
            }
            if (parentPid > 0) WatchParent(parentPid);
            string line;
            while ((line = Console.In.ReadLine()) != null)
            {
                if (line.Trim().Length == 0) continue;
                Dictionary<string, string> command = Json.ParseFlat(line);
                string name = command.ContainsKey("cmd") ? command["cmd"] : "";
                if (name == "speak")
                {
                    string id = command.ContainsKey("id") ? command["id"] : "";
                    string path = command.ContainsKey("path") ? command["path"] : "";
                    session.BeginSpeak(id, path);
                }
                else if (name == "interrupt")
                {
                    session.Interrupt();
                }
                else if (name == "quit")
                {
                    break;
                }
                else if (name == "status")
                {
                    Json.Emit(Json.Object(
                        Json.Field("event", "status"),
                        Json.Bool("playing", session.Playing),
                        Json.Bool("aec", true)
                    ));
                }
            }
            session.Shutdown();
            return 0;
        }

        private static void WatchParent(int parentPid)
        {
            var watcher = new Thread(() =>
            {
                while (true)
                {
                    Thread.Sleep(1500);
                    try
                    {
                        Process.GetProcessById(parentPid);
                    }
                    catch (ArgumentException)
                    {
                        Environment.Exit(0);
                    }
                }
            })
            { IsBackground = true, Name = "say-pilot-parent-watch" };
            watcher.Start();
        }

        private static int RunSelfTest()
        {
            const int count = 16000 * 3;
            const int delay = 960;
            var random = new Random(7);
            var far = new short[count];
            var mic = new short[count];
            for (int index = 0; index < count; index++)
            {
                double signal = 8000.0 * Math.Sin(2.0 * Math.PI * 220.0 * index / 16000.0)
                    + 3000.0 * Math.Sin(2.0 * Math.PI * 430.0 * index / 16000.0)
                    + (random.NextDouble() - 0.5) * 2000.0;
                far[index] = (short)Math.Max(-32768.0, Math.Min(32767.0, signal));
                double echo = index >= delay ? 0.5 * far[index - delay] : 0.0;
                double noise = (random.NextDouble() - 0.5) * 300.0;
                mic[index] = (short)Math.Max(-32768.0, Math.Min(32767.0, echo + noise));
            }
            var canceller = new EchoCanceller();
            double micPower = 0.0, residualPower = 0.0;
            for (int offset = 0; offset + 320 <= count; offset += 320)
            {
                var micChunk = new short[320];
                var refChunk = new short[320];
                Array.Copy(mic, offset, micChunk, 0, 320);
                Array.Copy(far, offset, refChunk, 0, 320);
                short[] residual = canceller.Process(micChunk, refChunk);
                if (offset < 16000) continue;
                for (int index = 0; index < 320; index++)
                {
                    micPower += micChunk[index] * (double)micChunk[index];
                    residualPower += residual[index] * (double)residual[index];
                }
            }
            double erle = residualPower <= 0 ? 99.0
                : 10.0 * Math.Log10(micPower / residualPower);
            Json.Emit(Json.Object(
                Json.Field("event", "selftest"),
                Json.Bool("ok", true),
                Json.Number("erle_db", erle),
                Json.Bool("passed", erle >= 8.0)
            ));
            return erle >= 8.0 ? 0 : 1;
        }
    }
}
