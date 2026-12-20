<?php
/**
 * Read-only status page under Tools: queue counts, recent items, config
 * sanity. No actions here; the queue manages itself.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

class Pollen_Admin {

	public static function register_menu() {
		add_management_page(
			'Pollen Connector',
			'Pollen Connector',
			'manage_options',
			'pollen-connector',
			array( __CLASS__, 'render' )
		);
	}

	public static function render() {
		if ( ! current_user_can( 'manage_options' ) ) {
			return;
		}
		global $wpdb;
		$table  = Pollen_Queue::table();
		$counts = $wpdb->get_results(
			"SELECT status, COUNT(*) AS n FROM {$table} GROUP BY status", OBJECT_K
		);
		$recent = $wpdb->get_results(
			"SELECT id, kind, ref_id, status, attempts, last_error, updated_at
			 FROM {$table} ORDER BY updated_at DESC LIMIT 10"
		);
		$cached = (int) $wpdb->get_var( $wpdb->prepare(
			"SELECT COUNT(*) FROM {$wpdb->termmeta} WHERE meta_key = %s", 'pollen_summary'
		) );

		echo '<div class="wrap"><h1>Pollen Connector</h1>';

		echo '<h2>Configuration</h2><table class="widefat striped" style="max-width:640px"><tbody>';
		echo '<tr><td>API key configured</td><td>' . ( Pollen_API::configured() ? 'yes' : '<strong>NO - define POLLEN_API_KEY in wp-config.php</strong>' ) . '</td></tr>';
		echo '<tr><td>API base</td><td>' . esc_html( Pollen_API::base_url() ) . '</td></tr>';
		echo '<tr><td>Interest taxonomy</td><td>' . esc_html( Pollen_Summaries::taxonomy() ) . '</td></tr>';
		echo '<tr><td>Worker budget</td><td>' . (int) Pollen_Queue::calls_per_minute() . ' calls/min</td></tr>';
		echo '<tr><td>Worker next run</td><td>' . esc_html( wp_next_scheduled( 'pollen_worker_tick' ) ? wp_date( 'Y-m-d H:i:s', wp_next_scheduled( 'pollen_worker_tick' ) ) : 'NOT SCHEDULED' ) . '</td></tr>';
		echo '<tr><td>Cached summaries</td><td>' . $cached . '</td></tr>';
		echo '</tbody></table>';

		echo '<h2>Queue</h2><table class="widefat striped" style="max-width:640px"><tbody>';
		foreach ( array( 'queued', 'running', 'done', 'failed' ) as $status ) {
			$n = isset( $counts[ $status ] ) ? (int) $counts[ $status ]->n : 0;
			echo '<tr><td>' . esc_html( $status ) . '</td><td>' . $n . '</td></tr>';
		}
		echo '</tbody></table>';

		echo '<h2>Last 10 items</h2><table class="widefat striped"><thead><tr>
			<th>id</th><th>kind</th><th>ref</th><th>status</th><th>attempts</th><th>last error</th><th>updated (UTC)</th>
			</tr></thead><tbody>';
		foreach ( (array) $recent as $row ) {
			echo '<tr><td>' . (int) $row->id . '</td><td>' . esc_html( $row->kind ) . '</td><td>' . (int) $row->ref_id . '</td><td>'
				. esc_html( $row->status ) . '</td><td>' . (int) $row->attempts . '</td><td>'
				. esc_html( mb_substr( (string) $row->last_error, 0, 80 ) ) . '</td><td>' . esc_html( $row->updated_at ) . '</td></tr>';
		}
		if ( ! $recent ) {
			echo '<tr><td colspan="7">queue is empty</td></tr>';
		}
		echo '</tbody></table></div>';
	}
}

add_action( 'admin_menu', array( 'Pollen_Admin', 'register_menu' ) );
