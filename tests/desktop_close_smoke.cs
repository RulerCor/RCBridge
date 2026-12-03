// Compile with .NET Framework csc and a reference to the packaged WebView2 WinForms and Core DLLs.
// Run beside RCBridge.exe with a new, isolated profile directory as the only argument.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.WinForms;

class DesktopCloseSmoke {
    static T Field<T>(Form host, string name) {
        return (T)host.GetType().GetField(name, BindingFlags.NonPublic | BindingFlags.Instance).GetValue(host);
    }
    static void Check(bool ok, string message) {
        if (!ok) throw new InvalidOperationException(message);
    }
    static async Task WaitFor(Func<Task<bool>> condition) {
        var elapsed = Stopwatch.StartNew();
        while (!await condition()) {
            Check(elapsed.ElapsedMilliseconds < 15000, "Timed out waiting for desktop settings");
            await Task.Delay(100);
        }
    }
    [STAThread] static int Main(string[] args) {
        Check(args.Length == 1 && !Directory.Exists(args[0]), "Use a new smoke-test profile");
        Directory.CreateDirectory(args[0]);
        File.WriteAllText(Path.Combine(args[0], "config.json"),
            @"{""web_port"":0,""weflow_base_url"":"""",""access_token"":"""",""bot_nicknames"":[],""message_source"":""werc"",""send_method"":""werc""}");
        Environment.SetEnvironmentVariable("RCBRIDGE_HOME", Path.GetFullPath(args[0]));
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        var type = Assembly.LoadFrom(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "RCBridge.exe")).GetType("Workstation");
        var host = (Form)Activator.CreateInstance(type, true);
        var view = Field<WebView2>(host, "view");
        var tray = Field<NotifyIcon>(host, "tray");
        Process worker = null;
        Exception error = null;
        bool finished = false;
        host.Shown += async (sender, e) => {
            try {
                await WaitFor(async () => view.CoreWebView2 != null &&
                    await view.ExecuteScriptAsync("typeof switchTab === 'function'") == "true");
                await view.ExecuteScriptAsync("document.querySelector('[data-tab=settings]').click()");
                await WaitFor(async () => await view.ExecuteScriptAsync(
                    "!document.getElementById('window_close_behavior').disabled") == "true");
                Check(await view.ExecuteScriptAsync("document.getElementById('window_close_behavior').value") == "\"tray\"", "Default must be tray");
                worker = Field<Process>(host, "service");
                host.Close();
                Check(!host.Visible && tray.Visible && !worker.HasExited, "Tray default must keep the worker running");
                var mouseClick = typeof(NotifyIcon).GetMethod("OnMouseClick", BindingFlags.NonPublic | BindingFlags.Instance);
                mouseClick.Invoke(tray, new object[] { new MouseEventArgs(MouseButtons.Right, 1, 0, 0, 0) });
                Check(!host.Visible && tray.Visible, "Right click must not restore the window");
                mouseClick.Invoke(tray, new object[] { new MouseEventArgs(MouseButtons.Left, 1, 0, 0, 0) });
                Check(host.Visible && !tray.Visible && !worker.HasExited, "A single left click must restore the running window");
                host.Close();
                tray.ContextMenuStrip.Items[0].PerformClick();
                Check(host.Visible && !tray.Visible, "Tray menu must restore the window");
                await view.ExecuteScriptAsync(@"{
                    const select = document.getElementById('window_close_behavior');
                    select.value = 'exit';
                    select.dispatchEvent(new Event('change'));
                }");
                await WaitFor(async () => await view.ExecuteScriptAsync(
                    "!document.getElementById('window_close_behavior').disabled && document.getElementById('window_close_behavior').value === 'exit'") == "true");
                host.Close();
                Check(host.IsDisposed, "Saved preference must exit directly without a restart");
                finished = true;
            } catch (Exception ex) {
                error = ex;
                Application.Exit();
            }
        };
        Application.Run(host);
        Check(error == null, error == null ? "" : error.ToString());
        Check(finished && worker.WaitForExit(12000), "Exiting must stop the desktop service");
        Console.WriteLine("PASS: default tray, single-click and menu restore, right click stays in tray, save via settings UI, immediate direct exit");
        return 0;
    }
}
