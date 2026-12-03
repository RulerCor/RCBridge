// Windows desktop host. Only same-origin requests from this window receive the session key.
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Collections.Generic;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: System.Reflection.AssemblyProduct("RCBridge")]
[assembly: System.Reflection.AssemblyDescription("RCBridge_Mon3trBot")]
class Workstation : Form {
    readonly WebView2 view = new WebView2();
    readonly string root = AppDomain.CurrentDomain.BaseDirectory;
    readonly string key = Guid.NewGuid().ToString("N") + Guid.NewGuid().ToString("N");
    readonly string profile;
    readonly NotifyIcon tray;
    readonly ContextMenuStrip trayMenu;
    Process service; string origin; bool closing, exitRequested;
    Workstation(string profile) {
        this.profile=profile;
        Text="RCBridge"; Icon=Icon.ExtractAssociatedIcon(Application.ExecutablePath);Width=1180;Height=820;MinimumSize=new Size(740,550);
        StartPosition=FormStartPosition.CenterScreen;view.Dock=DockStyle.Fill;Controls.Add(view);Shown+=async(s,e)=>await Open();
        trayMenu = new ContextMenuStrip();
        trayMenu.Items.Add("显示主窗口", null, (s, e) => RestoreWindow());
        trayMenu.Items.Add("退出程序", null, (s, e) => ExitProgram());
        tray = new NotifyIcon { Icon = Icon, Text = "RCBridge", ContextMenuStrip = trayMenu };
        tray.MouseClick += (s, e) => { if (e.Button == MouseButtons.Left && tray.Visible) RestoreWindow(); };
    }

    protected override void OnFormClosing(FormClosingEventArgs e) {
        if (e.CloseReason == CloseReason.UserClosing && !exitRequested && !ExitOnClose()) {
            e.Cancel = true;
            tray.Visible = true;
            Hide();
        }
        base.OnFormClosing(e);
        if (!e.Cancel) closing = true;
    }

    protected override void OnFormClosed(FormClosedEventArgs e) {
        tray.Visible = false;
        tray.Dispose();
        trayMenu.Dispose();
        if (service != null && !service.HasExited) service.StandardInput.Close();
        base.OnFormClosed(e);
    }

    bool ExitOnClose() {
        // Read the saved preference on each close so changes need no restart.
        try {
            using (var file = new FileStream(Path.Combine(profile, "config.json"), FileMode.Open,
                       FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (var reader = new StreamReader(file)) {
                var config = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
                object value;
                return config != null && config.TryGetValue("window_close_behavior", out value) && object.Equals(value, "exit");
            }
        } catch (IOException) { }
          catch (UnauthorizedAccessException) { }
          catch (ArgumentException) { }
          catch (InvalidOperationException) { }
        return false; // Keep the bridge running if there is no readable preference.
    }

    void RestoreWindow() {
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        tray.Visible = false;
        Activate();
    }

    void ExitProgram() {
        exitRequested = true;
        Close();
    }

    void FailAndExit(string message, string title) {
        if (closing) return;
        RestoreWindow();
        MessageBox.Show(this, message, title, MessageBoxButtons.OK, MessageBoxIcon.Error);
        ExitProgram();
    }

    async Task Open() {
        try {
            var info=new ProcessStartInfo(Path.Combine(root,@"python\python.exe"),"-I -X utf8 -B \""+Path.Combine(root,@"app\desktop\desktop_service.py")+"\"");
            info.UseShellExecute=false; info.CreateNoWindow=true; info.RedirectStandardOutput=true;info.RedirectStandardError=true;info.RedirectStandardInput=true;
            info.WorkingDirectory=root;
            info.EnvironmentVariables["RCBRIDGE_SESSION"]=key;
            info.EnvironmentVariables["RCBRIDGE_HOME"]=profile;
            var worker=new Process {StartInfo=info};
            worker.Start();
            service=worker;
            service.BeginErrorReadLine();
            string line;
            do {line=await service.StandardOutput.ReadLineAsync();if(line==null)throw new Exception("控制服务未就绪。请检查端口占用、本机配置及运行目录。 ");}while(!line.StartsWith("RCBRIDGE_READY "));
            if (closing) return;
            var port=int.Parse(line.Substring(15));origin="http://127.0.0.1:"+port;
            var environment = await CoreWebView2Environment.CreateAsync(null,Path.Combine(profile,"WebView2"));
            if (closing) return;
            await view.EnsureCoreWebView2Async(environment);
            if (closing) return;
            var web=view.CoreWebView2;web.Settings.AreDevToolsEnabled=false;web.Settings.IsStatusBarEnabled=false;web.Settings.AreDefaultContextMenusEnabled=false;
            web.AddWebResourceRequestedFilter("*",CoreWebView2WebResourceContext.All);
            web.WebResourceRequested+=(s,e)=>{Uri uri;if(Uri.TryCreate(e.Request.Uri,UriKind.Absolute,out uri)&&uri.GetLeftPart(UriPartial.Authority)==origin)e.Request.Headers.SetHeader("X-RCBridge-Session",key);};
            web.NavigationStarting+=(s,e)=>{Uri uri;if(!Uri.TryCreate(e.Uri,UriKind.Absolute,out uri)||uri.GetLeftPart(UriPartial.Authority)!=origin)e.Cancel=true;};
            web.NewWindowRequested+=(s,e)=>{e.Handled=true;};web.Navigate(origin+"/");
            service.Exited += (s, e) => {
                if (!closing && IsHandleCreated) BeginInvoke((Action)(() => FailAndExit("桥接控制服务已退出，请重新打开桌面端。", Text)));
            };
            service.EnableRaisingEvents = true;
        } catch (Exception e) {
            FailAndExit(e.Message, "RCBridge · 启动失败");
        }
    }
    [STAThread]static void Main(string[] args){
        if(args.Length==2 && args[0]=="--profile")
            Environment.SetEnvironmentVariable("RCBRIDGE_HOME",Path.GetFullPath(args[1]));
        var home = Environment.GetEnvironmentVariable("RCBRIDGE_HOME");
        var profile = string.IsNullOrEmpty(home)
            ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RCBridge")
            : Path.GetFullPath(home);
        var profileKey = profile.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar).ToUpperInvariant();
        string name;
        using (var sha = SHA256.Create())
            name = @"Local\RCBridge." + BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(profileKey))).Replace("-", "");

        // Create the signal before taking the lock so an early second launch can queue activation.
        using (var activate = new EventWaitHandle(false, EventResetMode.AutoReset, name + ".activate"))
        using (var instance = new Mutex(false, name)) {
            bool first;
            try { first = instance.WaitOne(0); }
            catch (AbandonedMutexException) { first = true; }
            if (!first) { activate.Set(); return; }
            try {
                Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);
                using (var host = new Workstation(profile)) {
                    var handle = host.Handle; // BeginInvoke needs a handle even during startup.
                    var listener = ThreadPool.RegisterWaitForSingleObject(activate, (unused, timedOut) => {
                        try { host.BeginInvoke((Action)(() => { if (!host.closing) host.RestoreWindow(); })); }
                        catch (InvalidOperationException) { } // The window closed while activation was queued.
                    }, null, Timeout.Infinite, false);
                    try { Application.Run(host); }
                    finally { listener.Unregister(null); }
                }
            } finally { instance.ReleaseMutex(); }
        }
    }
}
