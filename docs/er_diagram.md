# Database ER Diagram Explanation

This section explains the logical relationships between the required LMS tables.

## Core Entities

### 1. users
The `users` table stores all system users: students, teachers, and admins.

- `id` is the primary key.
- `email` is unique and used for login.
- `role` controls access permissions.
- `status` supports account activation/deactivation.

### 2. courses
The `courses` table stores all learning programs.

- `instructor_id` references `users.id`.
- One teacher can create many courses.
- Each course can have multiple enrollments, notes, videos, assignments, and results.

### 3. enrollments
The `enrollments` table tracks which students are enrolled in which courses.

- `student_id` references `users.id`
- `course_id` references `courses.id`
- A student can enroll in many courses.
- A course can have many enrolled students.
- `UNIQUE(student_id, course_id)` prevents duplicate enrollments.

### 4. notes
The `notes` table stores uploaded study material.

- `course_id` references `courses.id`
- `uploaded_by` references `users.id`
- A course can contain many notes.

### 5. videos
The `videos` table stores lecture metadata and YouTube links.

- `course_id` references `courses.id`
- `uploaded_by` references `users.id`
- A course can contain many videos.

### 6. assignments
The `assignments` table stores assignments created by teachers.

- `course_id` references `courses.id`
- `teacher_id` references `users.id`
- A course can contain many assignments.

### 7. submissions
The `submissions` table stores student assignment submissions.

- `assignment_id` references `assignments.id`
- `student_id` references `users.id`
- One student can submit once per assignment.

### 8. attendance
The `attendance` table stores attendance records for each student in each course.

- `course_id` references `courses.id`
- `student_id` references `users.id`
- `marked_by` references `users.id`
- A student can have one attendance record per class date per course.

### 9. results
The `results` table stores exam/assessment results.

- `student_id` references `users.id`
- `course_id` references `courses.id`
- `published_by` references `users.id`

### 10. notifications
The `notifications` table stores in-app notifications for users.

- `user_id` references `users.id`
- Optional `related_course_id` references `courses.id`
- Optional `related_assignment_id` references `assignments.id`

## Relationship Summary

- One user can be many students, teachers, or admins depending on role.
- One teacher can create many courses.
- One course can have many enrollments, notes, videos, assignments, and results.
- One assignment can have many submissions.
- One student can have many attendance records.
- One user can receive many notifications.

## Suggested Indexes

Recommended indexes are included in `database/schema.sql` for the following fields:

- `users.email`
- `users.role`
- `courses.instructor_id`
- `enrollments.student_id`
- `enrollments.course_id`
- `notes.course_id`
- `videos.course_id`
- `assignments.course_id`
- `assignments.due_date`
- `submissions.assignment_id`
- `attendance.course_id`
- `attendance.student_id`
- `attendance.class_date`
- `results.course_id`
- `notifications.user_id`
- `notifications.is_read`

## Database Design Notes

- `role` should ideally be constrained to known values such as `student`, `teacher`, and `admin`.
- `status` fields can be used to soft-disable entities without deleting records.
- `created_at` and `updated_at` timestamps ensure auditability.
- `file_path` and `youtube_url` allow storing file-based and link-based learning content.
