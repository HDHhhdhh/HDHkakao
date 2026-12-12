using System.Linq;

namespace Spoiler
{
    // Local suggestions only. The full timeline determines whether a reply
    // followed a request, even when the operator hides outgoing messages.
    internal static class ReplyTriage
    {
        private static readonly string[] Requests = {
            "?", "？", "되나요", "있나요", "인가요", "까요", "되죠", "가능한지", "알려주세", "알려줘",
            "부탁", "문의", "궁금", "여쭤", "상담", "통화", "연락주세", "연락가능", "확인해주세",
            "답변주세", "답장주세", "보내주세", "시간되실", "어떻게하", "어떻게되"
        };
        private static readonly string[] Attendance = {
            "결석", "지각", "못가", "못갈", "못올", "못오", "빠져야", "일정변경", "시간변경"
        };

        public static string Reason(NotificationPreview item)
        {
            if (item == null || item.IsMine || string.IsNullOrWhiteSpace(item.Message)) return null;
            string text = new string(item.Message.Where(ch => !char.IsWhiteSpace(ch)).ToArray());
            if (Attendance.Any(text.Contains)) return "출결 확인";
            if (Requests.Any(text.Contains))
            {
                if (text.Contains("보강") || text.Contains("수업시간")) return "일정 문의";
                if (text.Contains("통화") || text.Contains("상담")) return "상담 요청";
                return "질문·요청";
            }
            return null;
        }

        public static NotificationPreview Pending(ChatRoom room)
        {
            if (!room.HasStableIdentity) return null;
            for (int i = room.Messages.Count - 1; i >= 0; i--)
            {
                NotificationPreview item = room.Messages[i];
                if (item.IsMine) break;
                if (!item.ReplyHandled && Reason(item) != null) return item;
            }
            return null;
        }
    }
}
