$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;

public class CameraDriver {
    [ComImport,Guid("29840822-5B84-11D0-BD3B-00A0C911CE86"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ICreateDevEnum {
        [PreserveSig] int CreateClassEnumerator(ref Guid category, out IEnumMoniker it, int flags);
    }
    [ComImport,Guid("C6E13370-30AC-11D0-A18C-00A0C9118956"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAMCameraControl {
        [PreserveSig] int GetRange(int p,out int min,out int max,out int step,out int def,out int caps);
        [PreserveSig] int Set(int p,int value,int mode);
        [PreserveSig] int Get(int p,out int value,out int mode);
    }
    [ComImport,Guid("C6E13360-30AC-11D0-A18C-00A0C9118956"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAMVideoProcAmp {
        [PreserveSig] int GetRange(int p,out int min,out int max,out int step,out int def,out int caps);
        [PreserveSig] int Set(int p,int value,int mode);
        [PreserveSig] int Get(int p,out int value,out int mode);
    }
    // Field names below are the JSON API. Keep COM objects private.
    public sealed class Control {
        public int min, max, step, defaultValue, value;
        public bool auto, canAuto, canManual;
        internal int index, flags;
        internal Read read;
        internal Write write;

        internal bool Refresh() {
            if (read(index, out value, out flags) != 0) return false;
            auto = (flags & 1) != 0;
            return true;
        }
    }
    delegate int Range(int p, out int min, out int max, out int step, out int def, out int caps);
    internal delegate int Read(int p, out int value, out int flags);
    internal delegate int Write(int p, int value, int flags);

    readonly Dictionary<string, Dictionary<string, Control>> devices =
        new Dictionary<string, Dictionary<string, Control>>();
    readonly List<object> filters = new List<object>();
    readonly List<Action> pending = new List<Action>();
    readonly Stack<Action> undo = new Stack<Action>();

    static void Inspect(Dictionary<string, Control> device, string name, int index,
                        Range range, Read read, Write write) {
        var c = new Control { index=index, read=read, write=write };
        int caps;
        if (range(index, out c.min, out c.max, out c.step, out c.defaultValue, out caps) != 0
            || c.max < c.min || !c.Refresh()) return;
        c.step = Math.Max(1, c.step);
        c.canAuto = (caps & 1) != 0;
        // UVC power-line frequency may report neither Auto nor Manual.
        c.canManual = (caps & 2) != 0 || (caps == 0 && c.flags == 0);
        if (c.canManual || c.canAuto) device.Add(name, c);
    }

    public void Open(string side, string path) {
        var dev=(ICreateDevEnum)Activator.CreateInstance(Type.GetTypeFromCLSID(
            new Guid("62BE5D10-60EB-11D0-BD3B-00A0C911CE86")));
        var cat=new Guid("860BB310-5D01-11D0-BD3B-00A0C911CE86");
        var iid=new Guid("56A86895-0AD4-11CE-B03A-0020AF0BA770");
        IEnumMoniker it;
        if (dev.CreateClassEnumerator(ref cat, out it, 0) != 0) throw new Exception("offline");
        var mon = new IMoniker[1];
        while (it.Next(1, mon, IntPtr.Zero) == 0) {
            string id;
            mon[0].GetDisplayName(null, null, out id);
            // FFmpeg escapes DirectShow colons in its alternative device names.
            if (!String.Equals(id.Replace(':','_'), path, StringComparison.OrdinalIgnoreCase)) continue;
            object filter;
            mon[0].BindToObject(null, null, ref iid, out filter);
            filters.Add(filter);
            var controls = new Dictionary<string, Control>();
            devices.Add(side, controls);
            var cc = filter as IAMCameraControl;
            if (cc != null) {
                var names = "Pan Tilt Roll Zoom Exposure Iris Focus".Split(' ');
                for (int i=0; i<names.Length; i++)
                    Inspect(controls, names[i], i, cc.GetRange, cc.Get, cc.Set);
                Inspect(controls, "ExposurePriority", 19, cc.GetRange, cc.Get, cc.Set);
            }
            var vp = filter as IAMVideoProcAmp;
            if (vp != null) {
                var names = ("Brightness Contrast Hue Saturation Sharpness Gamma ColorEnable " +
                             "WhiteBalance Backlight Gain DigitalMultiplier DigitalLimit").Split(' ');
                for (int i=0; i<names.Length; i++)
                    Inspect(controls, names[i], i, vp.GetRange, vp.Get, vp.Set);
                Inspect(controls, "PowerLine", 13, vp.GetRange, vp.Get, vp.Set);
            }
            return;
        }
        throw new Exception("offline");
    }

    // Preflight both cameras before the first Set. Never send client flags or indices to COM.
    public void Prepare(string side, string name, int value, bool auto) {
        Control c;
        string field = side + "." + name;
        if (!devices[side].TryGetValue(name, out c) || !(auto ? c.canAuto : c.canManual)
            || value < c.min || value > c.max || ((long)value - c.min) % c.step != 0)
            throw new Exception("invalid " + field);
        int flags = auto ? 1 : (c.canAuto || c.flags != 0 ? 2 : 0);
        int prev = c.value, mode = c.flags;
        pending.Add(delegate {
            undo.Push(delegate {
                // Some UVC devices retain the last manual value when switched back to Auto.
                bool restoreManual = (mode & 1) != 0 && !auto && c.canManual;
                int manual = restoreManual ? c.write(c.index, prev, 2) : 0;
                int original = c.write(c.index, prev, mode);
                if (manual != 0 || original != 0) throw new Exception("restore " + field);
            });
            if (c.write(c.index, value, flags) != 0) throw new Exception("write " + field);
        });
    }

    public object Apply() {
        foreach (var update in pending) update();
        if (pending.Count > 0)
            foreach (var device in devices)
                foreach (var item in device.Value)
                    if (!item.Value.Refresh()) throw new Exception("read " + device.Key + "." + item.Key);
        return devices;
    }

    public bool Rollback() {
        bool ok = true;
        while (undo.Count > 0) {
            try { undo.Pop()(); }
            catch { ok = false; }
        }
        return ok;
    }
    public void Close() {
        foreach (var filter in filters) Marshal.ReleaseComObject(filter);
    }
}
'@
$request = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__INPUT__')) | ConvertFrom-Json
$driver = [CameraDriver]::new()
try {
    foreach ($camera in $request) {
        $driver.Open($camera.side, $camera.path)
        foreach ($item in $camera.changes) {
            $driver.Prepare($camera.side, $item.name, $item.value, $item.auto)
        }
    }
    $result = @{controls = $driver.Apply()}
} catch {
    $result = @{error = $_.Exception.GetBaseException().Message; rollback = $driver.Rollback()}
} finally {
    $driver.Close()
}
ConvertTo-Json -InputObject $result -Depth 6 -Compress
