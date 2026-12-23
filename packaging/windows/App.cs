// The Windows app: an icon in the notification area (next to the clock) that starts the dashboard's gateway, opens the
// dashboard in the browser and stops the gateway again. The dashboard itself is the Python code in the folder "app", run
// by the Python in the folder "python"; this program only starts and watches it. The Mac app is packaging/mac/main.swift,
// and the two do and say the same.
//
// Nothing inside the app's folder ever changes. A newer version replaces the whole folder: the gateway downloads it,
// checks it and starts a copy of this program with "--replace", which puts it in this one's place and opens it
// (src/asaw/gateway/winupdate.py). Opened that way ("--updated"), the app does not open the browser again.
//
// It is started in more ways, none of them by a person:
//   by ssh, when that needs a password (ASAW_GATEWAY_ANSWER): it hands on the gateway's answer and ends
//   --quit      ends the running app and its gateway, and waits for it (the installer and the uninstaller do this)
//   --forget    the same, then removes what the app saved on this computer (the uninstaller, when the person wants that)
//   --replace   see above
//
// It is written for the compiler that is part of every Windows (C# 5, .NET Framework 4.8), so that nothing has to be
// installed to build it or to run it.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Pipes;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

static class Program
{
    public const string Name = "Sovereign AI Workforce";
    public const string File = Name + ".exe";
    public static readonly string Folder = Path.GetDirectoryName(Path.GetFullPath(Assembly.GetExecutingAssembly().Location));

    public static string Version
    {
        get
        {
            var named = (AssemblyInformationalVersionAttribute)Attribute.GetCustomAttribute(Assembly.GetExecutingAssembly(), typeof(AssemblyInformationalVersionAttribute));
            return named == null ? "?" : named.InformationalVersion;
        }
    }

    [STAThread]
    static int Main(string[] args)
    {
        string pipe = Environment.GetEnvironmentVariable("ASAW_GATEWAY_ANSWER");
        if (!String.IsNullOrEmpty(pipe)) return Answer.HandOn(pipe);
        string first = args.Length > 0 ? args[0] : "";
        if (first == "--replace") return Replacement.Run(args);
        if (first == "--quit") return QuitAll() ? 0 : 1;
        if (first == "--forget") return QuitAll() && new Gateway().Run("erase --yes").Key ? 0 : 1;
        Directory.SetCurrentDirectory(Environment.SystemDirectory);                   // a folder somebody is "in" cannot be replaced
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (var instance = new Instance())
        {
            if (!instance.IsFirst) return instance.OpenAgain() ? 0 : 1;               // opened again while it runs: the dashboard opens again
            Application.Run(new Tray(instance, first == "--updated"));
        }
        return 0;
    }

    /// The app, its gateway and whatever else runs from this folder, so that the folder can be replaced or removed.
    private static bool QuitAll()
    {
        if (!Instance.AskToQuit(60)) return false;
        var gateway = new Gateway();                                                  // it can be there without the app, when that was ended by force
        Status status = gateway.Look();
        if (status != null && Gateway.IsOurs(status.Pid)) gateway.Stop();
        Replacement.EndAll(Folder);
        return true;
    }
}

/// ssh asks for a password by starting a program and reading what it prints. The gateway offers the answer on a pipe that
/// only this account can open. What ssh says it needs the answer for (args) is not looked at.
static class Answer
{
    public static int HandOn(string pipe)
    {
        try
        {
            var answer = new MemoryStream();
            using (var client = new NamedPipeClientStream(".", pipe, PipeDirection.In))
            {
                client.Connect(10000);
                for (int next = client.ReadByte(); next >= 0 && next != '\n'; next = client.ReadByte()) answer.WriteByte((byte)next);
            }
            answer.WriteByte((byte)'\n');
            using (Stream output = Console.OpenStandardOutput())
            {
                answer.WriteTo(output);
                output.Flush();
            }
            return 0;
        }
        catch (Exception)
        {
            return 1;
        }
    }
}

/// There is one app per signed-in person. Others find it by name: to have the dashboard opened again, or to ask it to quit.
sealed class Instance : IDisposable
{
    public readonly bool IsFirst;
    public readonly EventWaitHandle Open, Quit;
    private readonly Mutex mutex;

    public Instance()
    {
        try
        {
            mutex = new Mutex(true, Named("Running"), out IsFirst);
            Open = new EventWaitHandle(false, EventResetMode.AutoReset, Named("Open"));
            Quit = new EventWaitHandle(false, EventResetMode.AutoReset, Named("Quit"));
        }
        catch (UnauthorizedAccessException) { }                                       // it runs with more rights than this program: an installer that was run as administrator opened it
    }

    /// Have the running app open the dashboard. One that cannot be told so is left out: the gateway it started does it too.
    public bool OpenAgain()
    {
        if (Open != null) return Open.Set();
        var done = new Gateway().Run("open");
        if (!done.Key) MessageBox.Show("The dashboard could not be opened.\n\n" + done.Value, Program.Name, MessageBoxButtons.OK, MessageBoxIcon.Warning);
        return done.Key;
    }

    /// Every person has a private folder of their own (and so has every test), and the names go with it.
    private static string Named(string what)
    {
        using (var sha = SHA256.Create())
            return "Local\\ai.sovereign.workforce.dashboard." + what + "." + BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(new Gateway().Home.ToLowerInvariant())), 0, 6);
    }

    private static bool Runs()
    {
        try
        {
            Mutex found;
            if (!Mutex.TryOpenExisting(Named("Running"), out found)) return false;
            found.Dispose();
            return true;
        }
        catch (UnauthorizedAccessException)
        {
            return true;                                                              // it runs with more rights than this program
        }
    }

    /// Ask the running app to quit, without a question to the person. True when none runs (any more).
    public static bool AskToQuit(int seconds)
    {
        var watch = Stopwatch.StartNew();
        while (Runs())
        {
            try
            {
                EventWaitHandle quit;
                if (EventWaitHandle.TryOpenExisting(Named("Quit"), out quit))
                    using (quit) quit.Set();
            }
            catch (UnauthorizedAccessException)
            {
                return false;
            }
            for (int i = 0; i < 10 && Runs(); i++) Thread.Sleep(100);
            if (watch.Elapsed.TotalSeconds > seconds) return !Runs();
        }
        return true;
    }

    public void Dispose()
    {
        if (IsFirst) mutex.ReleaseMutex();
        foreach (var one in new IDisposable[] { mutex, Open, Quit }) if (one != null) one.Dispose();
    }
}

/// What a running gateway answers about itself.
sealed class Status
{
    public int Pid;
    public string State = "", Spark = "";
    public string Update = "";                                                        // the app's own update: "", downloading, ready, installing
    public string Newer = "";                                                         // a newer version of the app that this one can become

    public bool Busy
    {
        get { return State == "installing" || State == "updating" || State == "restarting"; }
    }
}

/// The gateway's command line and its side door for this person's own programs (control.key).
sealed class Gateway
{
    public readonly string Home;

    public Gateway()
    {
        string named = Environment.GetEnvironmentVariable("ASAW_GATEWAY_HOME");       // tests move it
        Home = !String.IsNullOrEmpty(named) ? named
            : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), Program.Name);
    }

    public string Log
    {
        get { return Path.Combine(Home, "gateway.out"); }
    }

    /// Run "python -m asaw.gateway <command>" and return whether it worked and what it said. Waits for it.
    public KeyValuePair<bool, string> Run(string command)
    {
        var start = new ProcessStartInfo(Path.Combine(Program.Folder, "python", "python.exe"), "-m asaw.gateway " + command);
        start.UseShellExecute = false;
        start.CreateNoWindow = true;
        start.RedirectStandardInput = start.RedirectStandardOutput = start.RedirectStandardError = true;
        start.StandardOutputEncoding = start.StandardErrorEncoding = Encoding.UTF8;
        var env = start.EnvironmentVariables;
        var names = new List<string>();
        foreach (string name in env.Keys) names.Add(name);
        foreach (string name in names)
            if (name.StartsWith("PYTHON", StringComparison.OrdinalIgnoreCase)) env.Remove(name);        // this Python, its library and nothing else
        env["PYTHONPATH"] = Path.Combine(Program.Folder, "app", "src");
        env["ASAW_GATEWAY_APP"] = Program.Version;
        env["ASAW_GATEWAY_ASKPASS"] = Path.Combine(Program.Folder, Program.File);
        env["NoDefaultCurrentDirectoryInExePath"] = "1";
        env["PATH"] = Path.Combine(Program.Folder, "openssh") + ";" + Environment.SystemDirectory + ";" + env["PATH"];       // the ssh inside the app, the curl of Windows
        try
        {
            using (var process = Process.Start(start))
            {
                process.StandardInput.Close();
                var said = new StringBuilder();
                DataReceivedEventHandler note = delegate(object sender, DataReceivedEventArgs line)
                {
                    if (line.Data != null) lock (said) said.AppendLine(line.Data);
                };
                process.OutputDataReceived += note;
                process.ErrorDataReceived += note;
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                process.WaitForExit();
                lock (said) return new KeyValuePair<bool, string>(process.ExitCode == 0, said.ToString().Trim());
            }
        }
        catch (Exception problem)
        {
            return new KeyValuePair<bool, string>(false, problem.Message);
        }
    }

    public static string ReadShared(string path)
    {
        using (var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
        using (var reader = new StreamReader(file, Encoding.UTF8)) return reader.ReadToEnd();
    }

    private static Dictionary<string, object> Part(Dictionary<string, object> whole, string name)
    {
        object found;
        return whole.TryGetValue(name, out found) && found is Dictionary<string, object> ? (Dictionary<string, object>)found : new Dictionary<string, object>();
    }

    private static string Words(Dictionary<string, object> whole, string name)
    {
        object found;
        return whole.TryGetValue(name, out found) && found is string ? (string)found : "";
    }

    /// Null: no gateway of this person answers.
    private Dictionary<string, object> Ask(string method, string path)
    {
        try
        {
            var json = new JavaScriptSerializer();
            int port = Convert.ToInt32(json.Deserialize<Dictionary<string, object>>(ReadShared(Path.Combine(Home, "gateway.json")))["port"]);
            string at = "http://127.0.0.1:" + port, key = null;
            if (method == "POST")
            {
                key = ReadShared(Path.Combine(Home, "control.key")).Trim();
                if (!IsOwn(json, at, port, key)) return null;
            }
            return json.Deserialize<Dictionary<string, object>>(Fetch(method, at + path, key));
        }
        catch (Exception)
        {
            return null;
        }
    }

    /// Another program on this computer can sit on the port, so the gateway shows that it knows the key before the key is
    /// sent there ("proof" in src/asaw/gateway/server.py).
    private static bool IsOwn(JavaScriptSerializer json, string at, int port, string key)
    {
        string question = Guid.NewGuid().ToString("N");
        object proof;
        if (!json.Deserialize<Dictionary<string, object>>(Fetch("GET", at + "/healthz", null, question)).TryGetValue("proof", out proof)) return false;
        using (var hmac = new HMACSHA256(Encoding.UTF8.GetBytes(key)))
            return (proof as string) == BitConverter.ToString(hmac.ComputeHash(Encoding.UTF8.GetBytes("asaw-gateway " + port + " " + question))).Replace("-", "").ToLowerInvariant();
    }

    public static string Fetch(string method, string address, string key, string question = null)
    {
        var request = (HttpWebRequest)WebRequest.Create(address);
        request.Method = method;
        request.Proxy = null;                                                         // it is on this computer: never through a proxy
        request.Timeout = request.ReadWriteTimeout = 5000;
        request.KeepAlive = false;
        if (key != null) request.Headers["X-ASAW-Control"] = key;
        if (question != null) request.Headers["X-ASAW-Ask"] = question;
        if (method == "POST") request.ContentLength = 0;
        using (var answer = (HttpWebResponse)request.GetResponse())
        using (var reader = new StreamReader(answer.GetResponseStream(), Encoding.UTF8)) return reader.ReadToEnd();
    }

    /// Null: no gateway of this person answers.
    public Status Look()
    {
        var answer = Ask("POST", "/gateway/control/status");
        if (answer == null || !answer.ContainsKey("pid")) return null;
        var status = new Status();
        status.Pid = Convert.ToInt32(answer["pid"]);
        var connection = Part(answer, "connection");
        status.State = Words(connection, "state");
        status.Spark = Words(Part(connection, "spark"), "name");
        var mine = Part(answer, "app_update");
        object can;
        if (mine.TryGetValue("can", out can) && true.Equals(can))
        {
            status.Update = Words(mine, "state");
            status.Newer = Words(mine, "ready");
            if (status.Newer == "") status.Newer = Words(mine, "available");
        }
        return status;
    }

    /// Was it started from this app? A gateway that somebody started from a project folder is theirs to stop.
    public static bool IsOurs(int pid)
    {
        try
        {
            using (var process = Process.GetProcessById(pid)) return Replacement.IsInside(process.MainModule.FileName, Program.Folder);
        }
        catch (Exception)
        {
            return false;
        }
    }

    /// The new version of the app takes this one's place now (downloaded first when it is not yet).
    public bool UpdateNow()
    {
        return Ask("POST", "/gateway/control/app-update") != null;
    }

    public void Stop()
    {
        Ask("POST", "/gateway/control/stop");
        for (int i = 0; i < 50 && Ask("GET", "/healthz") != null; i++) Thread.Sleep(100);
    }
}

/// The icon next to the clock and its menu.
sealed class Tray : ApplicationContext
{
    private readonly Gateway gateway = new Gateway();
    private readonly Control thread = new Control();                                  // what brings an answer back to this thread
    private readonly NotifyIcon icon = new NotifyIcon();
    private readonly ContextMenuStrip menu = new ContextMenuStrip();
    private readonly ToolStripMenuItem statusLine = new ToolStripMenuItem("Starting\u2026");
    private readonly ToolStripMenuItem updateLine = new ToolStripMenuItem("Update");
    private readonly ToolStripMenuItem openLine = new ToolStripMenuItem("Open Dashboard");
    private readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    private readonly Icon bright = Load("app.ico"), dim = Load("dim.ico");
    private bool opening, looking, quitting;

    public Tray(Instance instance, bool quiet)
    {
        GC.KeepAlive(thread.Handle);                                                  // made now, on this thread
        statusLine.Enabled = false;
        updateLine.Visible = false;
        openLine.Font = new Font(openLine.Font, FontStyle.Bold);                      // what a click on the icon does
        var about = new ToolStripMenuItem("About " + Program.Name);
        var quit = new ToolStripMenuItem("Quit");
        menu.ShowImageMargin = false;
        menu.Items.AddRange(new ToolStripItem[] { statusLine, updateLine, new ToolStripSeparator(), openLine, new ToolStripSeparator(), about, quit });
        updateLine.Click += delegate { UpdateNow(); };
        openLine.Click += delegate { OpenDashboard(); };
        about.Click += delegate { About(); };
        quit.Click += delegate { Quit(true); };
        menu.Opening += delegate { timer.Interval = 2000; Refresh(); };
        menu.Closed += delegate { timer.Interval = 10000; };
        icon.Icon = bright;
        icon.Text = Program.Name;
        icon.ContextMenuStrip = menu;
        icon.MouseClick += delegate(object sender, MouseEventArgs click) { if (click.Button == MouseButtons.Left) OpenDashboard(); };
        icon.Visible = true;
        timer.Interval = 10000;
        timer.Tick += delegate { Refresh(); };
        timer.Start();
        ThreadPool.RegisterWaitForSingleObject(instance.Open, delegate { Back(OpenDashboard); }, null, Timeout.Infinite, false);
        ThreadPool.RegisterWaitForSingleObject(instance.Quit, delegate { Back(delegate { Quit(false); }); }, null, Timeout.Infinite, false);
        SystemEvents.SessionEnding += delegate { Back(Leave); };
        if (quiet) Start("start"); else OpenDashboard();                              // after an update the browser that was open finds the gateway by itself
    }

    private static Icon Load(string name)
    {
        using (Stream file = Assembly.GetExecutingAssembly().GetManifestResourceStream(name)) return new Icon(file, SystemInformation.SmallIconSize);
    }

    /// Do something slow elsewhere, then go on here.
    private void Away<T>(Func<T> work, Action<T> then)
    {
        ThreadPool.QueueUserWorkItem(delegate
        {
            T found = work();
            Back(delegate { then(found); });
        });
    }

    private void Back(Action work)
    {
        try { thread.BeginInvoke(work); }
        catch (InvalidOperationException) { }                                         // the app has ended meanwhile
    }

    // ---- what it shows
    private void Refresh()
    {
        if (looking || opening || quitting) return;
        looking = true;
        Away(gateway.Look, delegate(Status status)
        {
            looking = false;
            if (!opening && !quitting) Show(status);
        });
    }

    private void Show(Status status)
    {
        statusLine.Text = Words(status);
        updateLine.Visible = status != null && status.Newer != "";
        if (updateLine.Visible)
        {
            updateLine.Enabled = status.Update != "downloading" && status.Update != "installing" && !status.Busy;
            updateLine.Text = (status.Update == "downloading" ? "Downloading Version " + status.Newer + "\u2026"
                : status.Update == "installing" ? "Installing Version " + status.Newer + "\u2026" : "Update to Version " + status.Newer);
        }
        icon.Icon = status == null ? dim : bright;
        string text = Program.Name + ": " + statusLine.Text;
        icon.Text = text.Length > 63 ? text.Substring(0, 62) + "\u2026" : text;       // Windows takes no more
    }

    private static string Words(Status status)
    {
        if (status == null) return "The dashboard is not running";
        string spark = status.Spark == "" ? "a Spark" : status.Spark;
        switch (status.State)
        {
            case "connected": return "Connected to " + spark;
            case "connecting": return "Connecting to " + spark + "\u2026";
            case "reconnecting": return "Reconnecting to " + spark + "\u2026";
            case "installing": return "Setting up " + spark + "\u2026";
            case "updating": return "Updating " + spark + "\u2026";
            case "restarting": return "Restarting " + spark + "\u2026";
            case "needs_login": return spark + " needs your password";
            case "error": return "Could not connect to " + spark;
            default: return "Not connected to a Spark";
        }
    }

    // ---- what it does
    private void OpenDashboard()
    {
        if (opening || quitting) return;
        statusLine.Text = "Opening the dashboard\u2026";
        Start("open");
    }

    private void Start(string command)
    {
        opening = true;
        openLine.Enabled = false;
        Away(delegate { return gateway.Run(command); }, delegate(KeyValuePair<bool, string> done)
        {
            opening = false;
            openLine.Enabled = true;
            if (quitting) return;
            Refresh();
            if (!done.Key) CouldNotStart(done.Value);
            else if (command == "open") Introduce();
        });
    }

    /// Once, after the first start: Windows puts a new icon behind the arrow next to the clock, where nobody looks for it.
    private void Introduce()
    {
        string mark = Path.Combine(gateway.Home, "introduced");
        try
        {
            if (File.Exists(mark)) return;
            File.WriteAllText(mark, "The icon next to the clock was pointed out once.\n");
            icon.ShowBalloonTip(10000, "The dashboard is open in your browser", "This icon shows which Spark is connected. Right-click it to update or quit.", ToolTipIcon.None);
        }
        catch (Exception) { }
    }

    private static DialogResult Say(string text, MessageBoxButtons buttons, MessageBoxIcon kind)
    {
        using (var front = new Form())                                                // an app without a window would open the message behind the others
        {
            front.TopMost = true;
            return MessageBox.Show(front, text, Program.Name, buttons, kind, MessageBoxDefaultButton.Button2);
        }
    }

    private void CouldNotStart(string said)
    {
        string reason = said;
        try                                                                           // "did not start, see the log": the last line there is the gateway's own reason
        {
            if (said.Contains(Path.GetFileName(gateway.Log)))
            {
                string[] lines = Gateway.ReadShared(gateway.Log).Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries);
                if (lines.Length > 0) reason = lines[lines.Length - 1];
            }
        }
        catch (Exception) { }
        if (reason.Length > 400) reason = reason.Substring(0, 400);
        if (Say("The dashboard could not be opened.\n\n" + reason + "\n\nDo you want to see the log?", MessageBoxButtons.YesNo, MessageBoxIcon.Warning) == DialogResult.Yes)
            Process.Start("explorer.exe", "/select,\"" + gateway.Log + "\"");
    }

    private void UpdateNow()
    {
        updateLine.Enabled = false;
        Away(gateway.UpdateNow, delegate(bool worked)
        {
            if (!worked) Say("The app could not be updated now.\n\nOpen the dashboard and look under Software updates for the reason.", MessageBoxButtons.OK, MessageBoxIcon.Information);
            Refresh();
        });
    }

    private static void About()
    {
        Say(Program.Name + "\nVersion " + Program.Version + "\n\nPrivate AI agents that run entirely on your own NVIDIA DGX Spark.", MessageBoxButtons.OK, MessageBoxIcon.Information);
    }

    /// The gateway goes with the app, unless somebody started it from a project folder.
    private void Quit(bool ask)
    {
        if (quitting) return;
        if (opening)                                                                  // a gateway that is just starting is stopped too
        {
            var later = new System.Windows.Forms.Timer();
            later.Interval = 300;
            later.Tick += delegate { later.Dispose(); Quit(ask); };
            later.Start();
            return;
        }
        Away(gateway.Look, delegate(Status status)
        {
            if (quitting) return;
            bool ours = status != null && Gateway.IsOurs(status.Pid);
            if (ours && ask && status.Busy && Say("Quit while work is going on?\n\n" + Words(status) + " If you quit now, it may stay unfinished, or finish without the dashboard noticing.",
                MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes) return;
            quitting = true;
            statusLine.Text = "Quitting\u2026";
            Away(delegate { if (ours) gateway.Stop(); return true; }, delegate(bool done) { Leave(); });
        });
    }

    private void Leave()
    {
        quitting = true;
        timer.Stop();
        icon.Visible = false;
        icon.Dispose();
        ExitThread();
    }
}

/// Puts a newer version of the app in this one's place. It runs from a copy outside the app's folder, started by the
/// gateway, which is about to stop. Its words go to gateway.out.
///
///     --replace <the gateway's process> <app> <new> <previous> <port> <version> <failed>
static class Replacement
{
    private static string version = "";

    private static void Say(string what)
    {
        Console.WriteLine(DateTime.Now.ToString("yyyy-MM-ddTHH:mm:ss") + " Windows app update to " + version + ": " + what);
        Console.Out.Flush();
    }

    public static bool IsInside(string file, string folder)
    {
        return Path.GetFullPath(file).StartsWith(Path.GetFullPath(folder).TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase);
    }

    public static int Run(string[] args)
    {
        if (args.Length != 8) return 2;
        int gateway = Int32.Parse(args[1]), port = Int32.Parse(args[5]), limit;
        string app = args[2], fresh = args[3], previous = args[4], failed = args[7];
        version = args[6];
        if (!Int32.TryParse(Environment.GetEnvironmentVariable("ASAW_APP_UPDATE_WAIT"), out limit)) limit = 120;
        try
        {
            return Swap(gateway, app, fresh, previous, port, failed, limit);
        }
        catch (Exception problem)
        {
            Say("it stopped (" + problem.Message + ")");
            return 1;
        }
    }

    private static int Swap(int gateway, string app, string fresh, string previous, int port, string failed, int limit)
    {
        Thread.Sleep(1000);
        Say("starting");
        if (!Instance.AskToQuit(60))
        {
            Say("the app did not quit, so nothing was changed");
            return 1;
        }
        if (!Gone(gateway, 10)) End(gateway);
        if (!Gone(gateway, 20))
        {
            Say("the gateway did not stop, so nothing was changed");
            Start(app);
            return 1;
        }
        EndAll(app);
        Remove(previous);
        if (!Move(app, previous))
        {
            Say("the app could not be moved aside, so nothing was changed");
            Start(app);
            return 1;
        }
        if (!PutInPlace(fresh, app, previous))
        {
            Say("the new app could not be put in place; the old one goes back");
            Back(app, previous);
            return 1;
        }
        Say("in place, opening it");
        Start(app);
        var watch = Stopwatch.StartNew();
        while (!Answers(port))
        {
            if (watch.Elapsed.TotalSeconds > limit)
            {
                Say("it did not start within two minutes; the old app goes back and this version is not tried again");
                try { File.WriteAllText(failed, "it did not start\n"); }
                catch (Exception problem) { Say(problem.Message); }
                Instance.AskToQuit(10);
                EndAll(app);
                if (Directory.Exists(previous)) Back(app, previous); else Say("the old app is missing too; download the app again");
                return 1;
            }
            Thread.Sleep(1000);
        }
        Remove(previous);
        Remove(Path.GetDirectoryName(fresh));
        NoteVersion(app);
        Say("done");
        return 0;
    }

    /// The new app where the old one was. The old one is out of its place now, so whatever goes wrong from here on is answered
    /// with "false" and not thrown.
    private static bool PutInPlace(string fresh, string app, string previous)
    {
        try { Directory.SetLastWriteTimeUtc(previous, DateTime.UtcNow); }             // kept from now on, not from when it was installed
        catch (Exception) { }
        try
        {
            if (!Move(fresh, app)) return false;
            foreach (string file in Directory.GetFiles(previous, "unins*"))           // Windows removes the app with these
            {
                string from = file, to = Path.Combine(app, Path.GetFileName(file));
                if (!Again(delegate { File.Copy(from, to, true); }, delegate { return File.Exists(to); })) return false;
            }
            return true;
        }
        catch (Exception problem)
        {
            Say(problem.Message);
            return false;
        }
    }

    /// The old app in its place again, and open.
    private static void Back(string app, string previous)
    {
        bool back = false;
        try { back = Remove(app) && Move(previous, app); }
        catch (Exception problem) { Say(problem.Message); }
        if (back) Start(app); else Say("the old app could not be put back; download the app again");
    }

    private static void Start(string app)
    {
        var start = new ProcessStartInfo(Path.Combine(app, Program.File), "--updated");
        start.UseShellExecute = true;                                                 // with nothing of this process open in it
        start.WorkingDirectory = Environment.SystemDirectory;
        try { using (Process.Start(start)) { } }
        catch (Exception problem) { Say("it could not be opened (" + problem.Message + ")"); }
    }

    private static bool Answers(int port)
    {
        try { return Gateway.Fetch("GET", "http://127.0.0.1:" + port + "/healthz", null).Contains("\"asaw-gateway\""); }
        catch (Exception) { return false; }
    }

    private static bool Gone(int pid, int seconds)
    {
        try { using (var process = Process.GetProcessById(pid)) return process.WaitForExit(seconds * 1000); }
        catch (ArgumentException) { return true; }
        catch (Exception) { return false; }
    }

    private static void End(int pid)
    {
        try { using (var process = Process.GetProcessById(pid)) process.Kill(); }
        catch (Exception) { }
    }

    /// Whatever still runs from the app's folder keeps it from being moved. This program itself is left out, and so is the
    /// uninstaller, which waits for it.
    public static void EndAll(string app)
    {
        int mine;
        using (var self = Process.GetCurrentProcess()) mine = self.Id;
        foreach (var process in Process.GetProcesses())
            using (process)
            {
                try
                {
                    string file = process.MainModule.FileName;
                    if (process.Id == mine || !IsInside(file, app) || Path.GetFileName(file).StartsWith("unins", StringComparison.OrdinalIgnoreCase)) continue;
                    process.Kill();
                    process.WaitForExit(5000);
                }
                catch (Exception) { }                                                 // another person's process, or one that has just ended
            }
    }

    /// A virus scanner or a file that was just closed can keep a folder for a moment: try for a while.
    private static bool Again(Action work, Func<bool> done)
    {
        for (int i = 0; i < 60; i++)
        {
            try { work(); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            if (done()) return true;
            Thread.Sleep(250);
        }
        return false;
    }

    private static bool Remove(string folder)
    {
        return Again(delegate { if (Directory.Exists(folder)) Directory.Delete(folder, true); }, delegate { return !Directory.Exists(folder); });
    }

    private static bool Move(string from, string to)
    {
        if (String.Equals(Path.GetPathRoot(from), Path.GetPathRoot(to), StringComparison.OrdinalIgnoreCase))
            return Again(delegate { Directory.Move(from, to); }, delegate { return Directory.Exists(to) && !Directory.Exists(from); });
        // To another disk it is copied. It gets another name first: that works at once or not at all, so nothing is ever half gone.
        string aside = from + ".old";
        if (!Remove(aside) || !Again(delegate { Directory.Move(from, aside); }, delegate { return Directory.Exists(aside) && !Directory.Exists(from); })) return false;
        if (!Again(delegate { Copy(aside, to); }, delegate { return Directory.Exists(to); }))
        {
            Again(delegate { Directory.Move(aside, from); }, delegate { return Directory.Exists(from); });
            return false;
        }
        Remove(aside);
        return true;
    }

    private static void Copy(string from, string to)
    {
        string part = to + ".part";
        if (Directory.Exists(part)) Directory.Delete(part, true);
        Directory.CreateDirectory(part);
        foreach (string folder in Directory.GetDirectories(from, "*", SearchOption.AllDirectories)) Directory.CreateDirectory(part + folder.Substring(from.Length));
        foreach (string file in Directory.GetFiles(from, "*", SearchOption.AllDirectories)) File.Copy(file, part + file.Substring(from.Length));
        Directory.Move(part, to);
    }

    /// "Installed apps" in Windows shows the version that is there now.
    private static void NoteVersion(string app)
    {
        try
        {
            using (var all = Registry.CurrentUser.OpenSubKey("Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall", true))
                foreach (string name in all.GetSubKeyNames())
                    using (var item = all.OpenSubKey(name, true))
                    {
                        string place = item == null ? null : item.GetValue("InstallLocation") as string;
                        if (!String.IsNullOrEmpty(place) && String.Equals(Path.GetFullPath(place).TrimEnd('\\'), Path.GetFullPath(app).TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
                            item.SetValue("DisplayVersion", version);
                    }
        }
        catch (Exception) { }
    }
}
