using System;
using System.Globalization;
using System.IO;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Security.Cryptography;
using System.Text;

namespace Spoiler
{
    // KakaoSender imports only the current tablet account's explicitly
    // selected tasks. The filename is stable across retries and contains no IDs.
    internal static class FollowUpExport
    {
        [DataContract]
        private sealed class TaskRecord
        {
            [DataMember(Name = "account_id")] public string AccountId;
            [DataMember(Name = "chat_id")] public string ChatId;
            [DataMember(Name = "log_id")] public string LogId;
            [DataMember(Name = "title")] public string Title;
            [DataMember(Name = "text")] public string Text;
            [DataMember(Name = "time")] public string Time;
            [DataMember(Name = "category")] public string Category;
        }

        private static string Hash(string value)
        {
            using (SHA256 hash = SHA256.Create())
                return BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(value))).Replace("-", "").ToLowerInvariant();
        }

        internal static string Save(string workRoot, string accountId, string roomTitle, NotificationPreview message)
        {
            if (string.IsNullOrWhiteSpace(accountId) || message == null || message.AccountId != accountId || message.IsMine
                || !RoomMetadataContract.ValidChatId(message.ChatId) || !RoomMetadataContract.ValidChatId(message.Id))
                throw new InvalidOperationException("A confirmed account, room and incoming message are required.");
            string directory = Path.Combine(workRoot, Hash(accountId.Trim()), "inbox");
            string path = Path.Combine(directory, Hash(message.ChatId + "/" + message.Id) + ".task");
            Directory.CreateDirectory(directory);
            TaskRecord record = new TaskRecord {
                AccountId = accountId, ChatId = message.ChatId, LogId = message.Id, Title = roomTitle,
                Text = ChatRoomGrouping.MessageForDisplay(message),
                Time = message.ReceivedAt.ToLocalTime().ToString("o", CultureInfo.InvariantCulture),
                Category = ReplyTriage.Reason(message) ?? "직접 확인"
            };
            byte[] encrypted;
            using (MemoryStream stream = new MemoryStream())
            {
                new DataContractJsonSerializer(typeof(TaskRecord)).WriteObject(stream, record);
                encrypted = ProtectedData.Protect(stream.ToArray(), Encoding.UTF8.GetBytes("HDHkakao.Task.v1"), DataProtectionScope.CurrentUser);
            }
            string temporary = Path.Combine(directory, Guid.NewGuid().ToString("N") + ".tmp");
            try
            {
                File.WriteAllBytes(temporary, encrypted);
                try { File.Move(temporary, path); }
                catch (IOException) { if (!File.Exists(path)) throw; }
            }
            finally { if (File.Exists(temporary)) File.Delete(temporary); }
            return path;
        }
    }
}
