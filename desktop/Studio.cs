using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

class Studio {
    [STAThread]
    static int Main(string[] args) {
        string root = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "Resources");
        bool test = Array.IndexOf(args, "--no-browser") >= 0;
        var start = new ProcessStartInfo(Path.Combine(root, @"runtime\pythonw.exe"),
            @"-B -s -E -X utf8 config\studio_app.py --desktop" + (test ? " --no-browser" : ""));
        start.WorkingDirectory = root;
        start.UseShellExecute = false;
        try {
            using (var server = Process.Start(start))
            using (var tray = new NotifyIcon())
            using (var timer = new Timer()) {
                var menu = new ContextMenuStrip();
                EventHandler open = delegate { Process.Start("http://127.0.0.1:19491/"); };
                menu.Items.Add("Open Studio", null, open);
                menu.Items.Add("Quit Studio", null, delegate { Application.Exit(); });
                tray.Icon = System.Drawing.SystemIcons.Application;
                tray.Text = "ShinyColors Studio";
                tray.ContextMenuStrip = menu;
                tray.DoubleClick += open;
                tray.Visible = !test;
                timer.Interval = 500;
                timer.Tick += delegate { if (server.HasExited) Application.Exit(); };
                timer.Start();
                Application.Run();
                if (!server.HasExited) { server.Kill(); return 0; }
                if (server.ExitCode != 0 && !test) MessageBox.Show("Studio startup failed. Check port 19491 and the application files.");
                return server.ExitCode;
            }
        } catch (Exception ex) {
            if (!test) MessageBox.Show(ex.Message, "Studio");
            return 1;
        }
    }
}
