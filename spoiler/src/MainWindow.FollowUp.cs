using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using Tokens = Spoiler.DesignTokens;

namespace Spoiler
{
    public sealed partial class MainWindow
    {
        private readonly Dictionary<string, NotificationPreview> _pendingRequests = new Dictionary<string, NotificationPreview>();
        private CheckBox _pendingOnly;
        private Grid _triageBar;
        private TextBlock _triagePreview;
        private TactileButton _handleRequest;
        private TactileButton _saveTask;
        private NotificationPreview _triageTarget;
        private bool _triageBusy;

        private Grid BuildTriageBar()
        {
            _triageBar = new Grid { Margin = new Thickness(0, Tokens.Room.Gap, 0, 0) };
            _triageBar.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            _triageBar.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            _triageBar.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            _triagePreview = RoomText("", Tokens.Room.Metadata, Tokens.Palette.Ink);
            _triagePreview.Name = "TriagePreview";
            _triagePreview.VerticalAlignment = VerticalAlignment.Center;
            _triagePreview.TextTrimming = TextTrimming.CharacterEllipsis;
            _triageBar.Children.Add(_triagePreview);
            _handleRequest = RoomButton("처리 완료", false);
            _handleRequest.Name = "HandleRequest";
            _handleRequest.Margin = new Thickness(Tokens.Room.Gap, 0, 0, 0);
            _handleRequest.Click += delegate { ChangeFollowUp(false); };
            Grid.SetColumn(_handleRequest, 1);
            _triageBar.Children.Add(_handleRequest);
            _saveTask = RoomButton("업무 추가", false);
            _saveTask.Name = "SaveTask";
            _saveTask.ToolTip = "표시된 원문과 대화방, 시각을 이 PC의 KakaoSender 업무 목록에 추가합니다.";
            _saveTask.Margin = new Thickness(Tokens.Room.Gap, 0, 0, 0);
            _saveTask.Click += delegate { ChangeFollowUp(true); };
            Grid.SetColumn(_saveTask, 2);
            _triageBar.Children.Add(_saveTask);
            return _triageBar;
        }

        private NotificationPreview VisibleRequest(ChatRoom room)
        {
            NotificationPreview request;
            return _pendingRequests.TryGetValue(room.Key, out request) && room.Messages.Contains(request) ? request : null;
        }

        private void UpdateTriage(ChatRoom room)
        {
            NotificationPreview request = room == null ? null : VisibleRequest(room);
            _triageTarget = room == null || !room.HasStableIdentity ? null :
                request ?? room.Messages.Reverse().TakeWhile(item => !item.IsMine).FirstOrDefault(item => item.ReplyHandled)
                    ?? room.Messages.LastOrDefault(item => !item.IsMine);
            _triageBar.Visibility = _triageTarget == null ? Visibility.Collapsed : Visibility.Visible;
            if (_triageTarget == null)
            {
                _triagePreview.Text = "";
                _triagePreview.ToolTip = null;
                return;
            }
            string label = request != null ? ReplyTriage.Reason(request) : _triageTarget.ReplyHandled ? "처리 완료" : "최근 수신";
            string time = _triageTarget.ReceivedAt.ToString("M/d HH:mm", KoreanCulture);
            string body = ChatRoomGrouping.MessageForDisplay(_triageTarget);
            _triagePreview.Text = label + " · " + time + "  " + body.Replace("\r", " ").Replace("\n", " ");
            _triagePreview.ToolTip = ChatRoomGrouping.DisplayAuthor(_triageTarget) + " · " + time + "\n" + body;
            _handleRequest.Visibility = request != null || _triageTarget.ReplyHandled ? Visibility.Visible : Visibility.Collapsed;
            _handleRequest.Content = _triageTarget.ReplyHandled ? "처리 취소" : "처리 완료";
            AutomationProperties.SetName(_handleRequest, (string)_handleRequest.Content);
            _handleRequest.ToolTip = "이 메시지의 답장 필요 표시만 변경합니다.";
            _handleRequest.IsEnabled = !_triageBusy;
            _saveTask.IsEnabled = !_triageBusy && _source != null && RoomMetadataContract.ValidChatId(_triageTarget.Id);
        }

        private async void ChangeFollowUp(bool export)
        {
            NotificationPreview item = _triageTarget;
            string accountId = _displayAccountId;
            int generation = _uiGeneration;
            if (_triageBusy || item == null || _scopeTransition || _connectionReloading || _exitRequested
                || !IsPreviewForAccount(item, _source == null ? accountId : _source.CurrentAccountId)
                || (export && _source == null)) return;
            string title = _selectedRoomTitle.Text;
            bool handled = !item.ReplyHandled;
            _triageBusy = true;
            _saveTask.IsEnabled = _handleRequest.IsEnabled = false;
            bool saved = false;
            try
            {
                if (export)
                {
                    string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "KakaoSender", "work");
                    await Task.Run(() => FollowUpExport.Save(root, accountId, title, item));
                    saved = true;
                }
                else
                {
                    saved = _source == null || await Task.Run(() => _source.SetReplyHandled(accountId, item.ChatId, item.Id, handled));
                }
            }
            catch (Exception) { saved = false; }
            if (_exitRequested || generation != _uiGeneration || accountId != _displayAccountId) return;
            _triageBusy = false;
            if (!saved)
                MessageBox.Show(this, "저장하지 못했습니다. 계정과 저장 공간을 확인해 주세요.", "업무 처리", MessageBoxButton.OK, MessageBoxImage.Warning);
            else if (export)
            {
                _statusText.Text = "KakaoSender 업무 목록에 추가했습니다 · " + title;
            }
            else
            {
                // A metadata refresh can replace the display object during the write.
                foreach (NotificationPreview current in _items.Where(row => row.Id == item.Id && row.ChatId == item.ChatId
                    && row.AccountId == accountId && !row.IsMine)) current.ReplyHandled = handled;
                _statusText.Text = (handled ? "처리 완료 · " : "처리 취소 · ") + title;
            }
            RenderRooms(false);
        }
    }
}
