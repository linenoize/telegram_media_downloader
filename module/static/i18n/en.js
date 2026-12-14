// English texts for layui, whose built-in language is Chinese. Load before layui.js.
window.LAYUI_GLOBAL = {
  i18n: {
    locale: 'en',
    messages: {
      en: {
        code: { copy: 'Copy code', copied: 'Copied', copyError: 'Copy failed', maximize: 'Maximize', restore: 'Restore', preview: 'Preview in a new window' },
        colorpicker: { clear: 'Clear', confirm: 'OK' },
        dropdown: { noData: 'No data' },
        flow: { loadMore: 'Load more', noMore: 'Nothing more' },
        form: {
          select: { noData: 'No data', noMatch: 'No match', placeholder: 'Please select' },
          validateMessages: { required: 'This field is required', phone: 'Invalid phone number', email: 'Invalid email address', url: 'Invalid link', number: 'Numbers only', date: 'Invalid date', identity: 'Invalid ID number' },
          verifyErrorPromptTitle: 'Notice'
        },
        laydate: {
          months: ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'],
          weeks: ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'],
          time: ['Hour', 'Minute', 'Second'],
          literal: { year: '' },
          selectDate: 'Select date', selectTime: 'Select time', startTime: 'Start time', endTime: 'End time',
          tools: { confirm: 'OK', clear: 'Clear', now: 'Now', reset: 'Reset' },
          rangeOrderPrompt: 'The end must not be before the start.\nPlease select again.',
          invalidDatePrompt: 'Outside the valid date or time range\n',
          formatErrorPrompt: 'Invalid date format. Use:\n{format}\n',
          autoResetPrompt: 'It has been reset',
          preview: 'Current selection'
        },
        layer: {
          confirm: 'OK', cancel: 'Cancel', defaultTitle: 'Information',
          prompt: { inputLengthPrompt: 'At most {length} characters' },
          photos: {
            noData: 'No pictures',
            tools: { rotate: 'Rotate', scaleX: 'Flip', zoomIn: 'Zoom in', zoomOut: 'Zoom out', reset: 'Reset', close: 'Close' },
            viewPicture: 'View original',
            urlError: { prompt: 'This picture cannot be loaded.\nGo to the next one?', confirm: 'Next', cancel: 'Close' }
          }
        },
        laypage: { prev: 'Prev', next: 'Next', first: 'First', last: 'Last', total: '{total} total', pagesize: '/ page', goto: 'Go to', page: '', confirm: 'Go' },
        table: {
          sort: { asc: 'Ascending', desc: 'Descending' },
          noData: 'No data',
          tools: {
            filter: { title: 'Columns' },
            export: { title: 'Export', noDataPrompt: 'The table is empty', compatPrompt: 'Export does not work in this browser', csvText: 'Export CSV file' },
            print: { title: 'Print', noDataPrompt: 'The table is empty' }
          },
          dataFormatError: 'Unexpected data. The success status should be: "{statusName}": {statusCode}',
          xhrError: 'Request failed: {msg}'
        },
        transfer: { noData: 'No data', noMatch: 'No match', title: ['List 1', 'List 2'], searchPlaceholder: 'Search' },
        tree: { defaultNodeName: 'Unnamed', noData: 'No data', deleteNodePrompt: 'Delete "{name}"?' },
        upload: {
          fileType: { file: 'file', image: 'image', video: 'video', audio: 'audio file' },
          validateMessages: {
            fileExtensionError: 'A selected {fileType} has an unsupported format',
            filesOverLengthLimit: 'At most {length} files at once',
            currentFilesLength: '{length} files selected',
            fileOverSizeLimit: 'Files must not be larger than {size}'
          },
          chooseText: '{length} files'
        },
        util: {
          timeAgo: { days: '{days} days ago', hours: '{hours} hours ago', minutes: '{minutes} minutes ago', future: 'In the future', justNow: 'Just now' },
          toDateString: { meridiem: function (hours) { return hours < 12 ? 'AM' : 'PM'; } }
        }
      }
    }
  }
};
