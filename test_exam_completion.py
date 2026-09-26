#!/usr/bin/env python3
"""Test script to verify exam completion calculation."""
from database import get_db_connection, close_db_connection

# Test for course 1, student 5
student_id = 5
course_id = 1

connection = get_db_connection()
try:
    cursor = connection.cursor(dictionary=True)
    
    print("=== EXAM COMPLETION CALCULATION TEST ===\n")
    
    # Total exams in course
    cursor.execute(
        "SELECT COUNT(*) AS total_exams FROM exams WHERE course_id = %s",
        (course_id,)
    )
    total_row = cursor.fetchone()
    total_exams = total_row["total_exams"] or 0
    print(f"Total exams in course {course_id}: {total_exams}")
    
    # Exams submitted by student
    cursor.execute(
        """
        SELECT COUNT(DISTINCT ea.exam_id) AS submitted_exams
        FROM exam_attempts ea
        JOIN exams e ON e.id = ea.exam_id
        WHERE ea.student_id = %s AND e.course_id = %s AND ea.status = 'submitted'
        """,
        (student_id, course_id)
    )
    submitted_row = cursor.fetchone()
    submitted_exams = submitted_row["submitted_exams"] or 0
    print(f"Exams submitted by student {student_id}: {submitted_exams}")
    
    # Calculate completion percentage
    completion_pct = round((submitted_exams / total_exams) * 100, 2) if total_exams else 100.0
    print(f"Exam completion percentage: {completion_pct}%\n")
    
    # Certificate eligibility breakdown
    print("=== CERTIFICATE ELIGIBILITY REQUIREMENTS ===\n")
    
    # Attendance
    cursor.execute(
        """
        SELECT COUNT(*) AS total_records,
               COALESCE(SUM(a.status IN ('present', 'late')), 0) AS attended_records
        FROM attendance a
        WHERE a.student_id = %s AND a.course_id = %s
        """,
        (student_id, course_id)
    )
    att_row = cursor.fetchone()
    total_records = att_row["total_records"] or 0
    attended_records = att_row["attended_records"] or 0
    attendance_pct = round((attended_records / total_records) * 100, 2) if total_records else 0.0
    attendance_ok = attendance_pct >= 75.0
    print(f"Attendance: {attendance_pct}% ({attended_records}/{total_records}) - {'✓ PASS' if attendance_ok else '✗ FAIL'}")
    
    # Assignments
    cursor.execute(
        """
        SELECT COUNT(*) AS total_assignments,
               COALESCE(SUM(s.status IN ('submitted', 'reviewed', 'graded')), 0) AS submitted_assignments
        FROM assignments a
        JOIN enrollments e ON e.course_id = a.course_id AND e.student_id = %s
        LEFT JOIN submissions s ON s.assignment_id = a.id AND s.student_id = e.student_id
        WHERE e.course_id = %s AND e.student_id = %s AND e.status != 'dropped'
        """,
        (student_id, course_id, student_id)
    )
    assign_row = cursor.fetchone()
    total_assignments = assign_row["total_assignments"] or 0
    submitted_assignments = assign_row["submitted_assignments"] or 0
    assignments_ok = total_assignments > 0 and submitted_assignments >= total_assignments
    print(f"Assignments: {submitted_assignments}/{total_assignments} submitted - {'✓ PASS' if assignments_ok else '✗ FAIL'}")
    
    # Exams
    exams_ok = completion_pct == 100.0
    print(f"Exams: {submitted_exams}/{total_exams} completed - {'✓ PASS' if exams_ok else '✗ FAIL'}\n")
    
    # Final eligibility
    eligible = attendance_ok and assignments_ok and exams_ok
    print(f"CERTIFICATE ELIGIBLE: {'YES' if eligible else 'NO'}")
    if not eligible:
        print("Failing requirements:")
        if not attendance_ok:
            print(f"  - Attendance {attendance_pct}% < 75%")
        if not assignments_ok:
            print(f"  - Assignments {submitted_assignments}/{total_assignments}")
        if not exams_ok:
            print(f"  - Exams {submitted_exams}/{total_exams}")

finally:
    close_db_connection(connection)
