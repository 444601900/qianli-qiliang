using System;
using System.IO;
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
 static int Main(string[] args){
  bool test=args.Length==1&&args[0]=="--test";
  try{
   Console.OutputEncoding=new UTF8Encoding(false);
   bool fresh;
   using(var mutex=new Mutex(true,@"Local\DramaPotentialRaiseLauncher19971",out fresh)){
    if(!fresh){if(!test)Process.Start("http://127.0.0.1:19971/");return 0;}
    string here=AppDomain.CurrentDomain.BaseDirectory;
    string dest=new DirectoryInfo(here).Name.Equals("RaiseKit",StringComparison.OrdinalIgnoreCase)?here:Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"DramaRaiseKit","RaiseKit");
    if(test&&!here.Equals(dest,StringComparison.OrdinalIgnoreCase))throw new Exception("测试目录应为 RaiseKit");
    Directory.CreateDirectory(dest);
    Directory.SetCurrentDirectory(dest);
    Console.WriteLine("潜力起量 RC8   正在校验程序，请稍候…");
    Console.WriteLine("工作目录  "+dest);
    Install();
    Directory.CreateDirectory("data");
    var si=new ProcessStartInfo(Path.GetFullPath(@"runtime\node.exe"),@"launcher\bootstrap.mjs"+(test?" --test":""));
    si.UseShellExecute=false;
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
