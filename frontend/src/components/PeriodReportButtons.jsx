import { useState } from 'react';
import { FileSpreadsheet } from 'lucide-react';
import { buildQuery, downloadFile } from '../lib/download';
import { toast } from '../lib/toast';

const isoDay = (date) => {
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 10);
};

function periodRange(period) {
    const today = new Date();
    const days = period === 'weekly' ? 7 : 30;
    return { start: isoDay(new Date(today.getTime() - (days - 1) * 86400000)), end: isoDay(today) };
}

const PERIODS = [['weekly', 'Weekly', 'last 7 days'], ['monthly', 'Monthly', 'last 30 days']];

export default function PeriodReportButtons({ endpoint, params = {}, label = 'report' }) {
    const [busy, setBusy] = useState(null);

    const download = async (period) => {
        if (busy) return;
        setBusy(period);
        try {
            const query = buildQuery({ ...params, ...periodRange(period) });
            await downloadFile(`/api/reports/${endpoint}${query}`, `EcoConnect_${endpoint}_${period}.xlsx`);
            toast(`${period === 'weekly' ? 'Weekly' : 'Monthly'} ${label} downloaded.`, 'success');
        } catch (error) {
            toast(error.message || 'Could not generate the report.', 'error');
        } finally {
            setBusy(null);
        }
    };

    return (
        <div className="flex shrink-0 flex-wrap gap-2" role="group" aria-label={`Generate ${label}`}>
            {PERIODS.map(([key, text, hint]) => (
                <button key={key} type="button" onClick={() => download(key)} disabled={Boolean(busy)}
                    className="eco-btn eco-btn-outline eco-btn-sm" title={`Excel ${label} for the ${hint}`}>
                    <FileSpreadsheet className="h-4 w-4" /> {busy === key ? 'Generating…' : `${text} report`}
                </button>
            ))}
        </div>
    );
}
