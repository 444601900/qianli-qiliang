using System;
using System.IO;
using System.Net;
using System.Net.NetworkInformation;
using System.IO.Compression;
using System.Diagnostics;
using System.Reflection;
using System.Security.Cryptography;
using System.Threading;
using System.Text;
class Launch {
 static string Hash(string path) {
  using(var f=File.OpenRead(path))using(var h=SHA256.Create())return BitConverter.ToString(h.ComputeHash(f)).Replace("-","").ToLowerInvariant();
 }
 static void Install(){
  int count=0;
  string backup=Path.Combine("program-backup",DateTime.Now.ToString("yyyyMMddHHmmssfff"));
  using(var s=Assembly.GetExecutingAssembly().GetManifestResourceStream("bundle"))
  using(var z=new ZipArchive(s,ZipArchiveMode.Read))
  using(var reader=new StreamReader(z.GetEntry("manifest.txt").Open())){
   string line;
   while((line=reader.ReadLine())!=null){
    string expected=line.Substring(0,64),rel=line.Substring(65);
    string file=Path.GetFullPath(rel);
    if(!file.StartsWith(Directory.GetCurrentDirectory()+Path.DirectorySeparatorChar,StringComparison.OrdinalIgnoreCase))throw new Exception("资源路径错误");
    if(File.Exists(file)&&(rel.StartsWith("config/")||Hash(file)==expected))continue;
    Directory.CreateDirectory(Path.GetDirectoryName(file));
    string tmp=file+"."+Guid.NewGuid().ToString("N").Substring(0,8);
    try{
     using(var input=z.GetEntry(rel).Open())using(var output=new FileStream(tmp,FileMode.CreateNew,FileAccess.Write))input.CopyTo(output);
     if(Hash(tmp)!=expected)throw new Exception("校验失败");
     if(File.Exists(file)){
      string copy=Path.GetFullPath(Path.Combine(backup,rel));
      Directory.CreateDirectory(Path.GetDirectoryName(copy));
      File.Replace(tmp,file,copy);
     }else File.Move(tmp,file);
     count++;
    } catch(Exception e){throw new Exception("无法安装 "+rel+"  "+e.Message);}
   }
  }
  Console.WriteLine("文件校验完成，已安装或修复 "+count+" 个文件。");
 }
 static string Legacy;
 static bool Reopen(bool test){
  Legacy=null;
  foreach(var ep in IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners()){
   if(ep.Port<19971||ep.Port>19976)continue;
   if(!ep.Address.Equals(IPAddress.Loopback)&&!ep.Address.Equals(IPAddress.Any)&&!ep.Address.Equals(IPAddress.IPv6Any))continue;
   string url="http://127.0.0.1:"+ep.Port+"/";
   try{
    var req=(HttpWebRequest)WebRequest.Create(url+"health");
    req.Proxy=null;
    req.AllowAutoRedirect=false;
    req.Timeout=1200;
    req.ReadWriteTimeout=1200;
    using(var res=(HttpWebResponse)req.GetResponse())
    using(var reader=new StreamReader(res.GetResponseStream())){
     if(res.StatusCode!=HttpStatusCode.OK||res.ContentLength>1024)continue;
     char[] buf=new char[1025];
     int n=reader.ReadBlock(buf,0,buf.Length);
     if(n>1024||!new string(buf,0,n).StartsWith("{\"ok\":true,\"service\":\"RaiseKit\",\"version\":\""))continue;
     if(!new string(buf,0,n).Contains("\"launcher\":\"rc87feishu\"")){
      Legacy=url;
      continue;
     }
    }
   }catch(WebException){continue;}catch(IOException){continue;}
   Console.WriteLine("潜力起量已运行，打开原服务 "+url);
   if(!test)Process.Start(url);
   return true;
  }
  return false;
 }
 static int Main(string[] args){
  bool test=args.Length==1&&args[0]=="--test";
  try{
   Console.OutputEncoding=new UTF8Encoding(false);
   bool fresh;
   using(var mutex=new Mutex(true,@"Local\DramaPotentialRaiseLauncher19971",out fresh)){
    bool notified=false;
    for(int i=0;;i++){
     if(Reopen(test))return 0;
     if(Legacy!=null&&!notified){
      Console.WriteLine("检测到旧版仍在运行 "+Legacy);
      Console.WriteLine("请确认任务结束，在旧页面右下角点【退出程序】。不要只关网页。");
      Console.WriteLine("保留此窗口，旧版退出后会自动启动新版，最多等待 5 分钟。");
      notified=true;
     }
     if(!fresh){
      try{fresh=mutex.WaitOne(0);}catch(AbandonedMutexException){fresh=true;}
     }
     if(fresh&&Legacy==null)break;
     if(i>=(notified?600:40))throw new Exception("仍有实例运行。请先从旧版引导页退出，再打开此程序。");
     Thread.Sleep(500);
    }
    string here=AppDomain.CurrentDomain.BaseDirectory;
    string dest=new DirectoryInfo(here).Name.Equals("RaiseKit",StringComparison.OrdinalIgnoreCase)?here:Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"DramaRaiseKit","RaiseKit");
    if(test&&!here.Equals(dest,StringComparison.OrdinalIgnoreCase))throw new Exception("测试目录应为 RaiseKit");
    Directory.CreateDirectory(dest);
    Directory.SetCurrentDirectory(dest);
    Console.WriteLine("潜力起量 RC8.7 飞书修复版   正在校验程序，请稍候…");
    Console.WriteLine("工作目录  "+dest);
    Install();
    Directory.CreateDirectory("data");
    var si=new ProcessStartInfo(Path.GetFullPath(@"runtime\node.exe"),@"launcher\bootstrap.mjs"+(test?" --test":""));
    si.UseShellExecute=false;
    si.EnvironmentVariables["RAISE_LAUNCHER_ID"]="rc87feishu";
    si.EnvironmentVariables.Remove("NODE_OPTIONS");
    si.EnvironmentVariables.Remove("NODE_PATH");
    using(var p=Process.Start(si)){
     p.WaitForExit();
     if(p.ExitCode!=0)throw new Exception("服务退出，错误码 "+p.ExitCode+"。请检查上方提示、19971 端口及目录写入权限。");
    }
   }
   return 0;
  }catch(Exception e){Console.WriteLine("启动失败  "+e.Message);if(!test&&!Console.IsInputRedirected)Console.ReadLine();return 1;}
 }
}
